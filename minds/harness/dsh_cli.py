"""dsh harness adapter for one mind.

``minds.mind_server`` imports this module beside the other harnesses' adapters
and calls its session functions for every conversation that runs on it. The
mind is selected by the ``MIND_NAME`` env var; everything mind-specific comes
from ``minds/<MIND_NAME>/runtime.yaml``.

dsh runs one resident process per conversation, one process per goal
dispatch, and one persistent process for a browser terminal. The resident one
is what lets a background child outlive the turn that sent it: its stdin takes
turns as JSON lines, one reader holds its stdout for the life of the process,
and a message it writes while no turn is in flight is an unsolicited turn,
handed to the mind's surface through the proactive buffer. A goal run still
owns a process, because the runner refuses `--goal-rounds` in a resident one
and two processes on one session store write a log dsh can then load for
neither resume nor create.

Unlike codex it takes the conversation id it is handed, through the
``@hive/dsh-headless-resumable`` surface in the harness tree. So the gateway's
conversation id *is* the harness session's id here, there is no second
provider-native id to carry, and the two spawn shapes are the same
conversation at different ages: ``--session-id`` for its first process and
``--resume`` for every one after, decided by whether dsh has that session on
disk. ``minds/pty_attach.claude_conversation_flags`` makes the same decision
the same way for claude.

The turn comes back as one line of JSON on stdout — the session it ran in, how
it stopped, the assistant text, an error code when there was one, and the tool
traffic — because an exit status can carry none of that and the tool traffic is
the measurement this harness is being evaluated on.

The system prompt is composed by hive-comms and shipped as
``system_prompt_blocks`` in the spawn payload; this module composes nothing.
It travels in a file rather than in argv, because a composed prompt plus a
user message runs past ``MAX_ARG_STRLEN`` (128 KiB), which caps one argv entry
however much room the whole command line has.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import concurrent.futures
import json
import os
import re
import signal
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp
import yaml
from fastapi.responses import JSONResponse, StreamingResponse

from core import mind_key
from minds.harness import chat_surface, role_files, role_guard
from minds import (
    context_overflow,
    failed_turn,
    models_api,
    runtime_api,
    transcript,
)
from minds.proactive import BUFFER as PROACTIVE_BUFFER, proactive_chat_id
from minds.pty_attach import (
    PtyUnavailable,
    TmuxTerminals,
    teardown as teardown_pty,
)
from core.hive_logging import configure_logging, log_event

MIND_NAME = os.environ.get("MIND_NAME", "example")
MINDS_ROOT = Path(__file__).resolve().parent.parent
MIND_DIR = MINDS_ROOT / MIND_NAME
PROJECT_DIR = Path("/usr/src/app")
#: The directory a harness turn runs in. The mind's own tree is the default and
#: is wrong for a mind under test: a model writing a relative path lands in the
#: hive's checkout rather than in its own work area, and the writes are
#: scattered where its next turn will not find them. A deployment that mounts a
#: work area names it here, and nothing else about the spawn changes.
SPAWN_DIR = Path(os.environ.get("DSH_SPAWN_DIR", str(PROJECT_DIR)))

log = configure_logging(f"hive-mind.minds.{MIND_NAME}")

RUNTIME_PATH = MIND_DIR / "runtime.yaml"
RUNTIME = yaml.safe_load(RUNTIME_PATH.read_text())
NAME: str = RUNTIME["name"]
MIND_ID: str = RUNTIME["mind_id"]
RUNTIME_ENV: dict[str, Any] = mind_key.runtime_env(RUNTIME.get("env", {}) or {})

NS_URL = os.environ.get("HIVE_MIND_SERVER_URL", "http://server:8420")

#: DSH_HOME is dsh's own knob: profiles, sessions and credentials live under it.
#: Only a dsh mind's `runtime_config_dir` is dsh's — on a mind whose default
#: harness is another, that key names the other harness's directory.
_DECLARED_DSH_HOME = os.environ.get("DSH_HOME") or (
    RUNTIME.get("runtime_config_dir")
    if runtime_api.harness_name(RUNTIME.get("harness")) == "dsh" else None
)
#: Never ``~/.dsh``: where nothing declares a home, the per-mind directory
#: counts only if somebody made it — see `home_declared`.
DSH_HOME = Path(_DECLARED_DSH_HOME or str(MIND_DIR / ".dsh"))


def home_declared() -> bool:
    """Whether this mind has a dsh home of its own to run dsh in."""
    return DSH_HOME.is_dir()


def hooks_config() -> str:
    """The hook file dsh's bridge reads, or "" for none.

    The environment's when it names one, else the mind's own
    ``$DSH_HOME/hooks.json`` when that exists. The availability check asks
    this same function, so "offered" and "runs with hooks" cannot disagree.
    """
    named = os.environ.get("DSH_HOOKS_CONFIG", "")
    if named:
        return named
    default = DSH_HOME / "hooks.json"
    return str(default) if default.is_file() else ""

#: The profile whose bundle layers mount the resumable surface. A profile is
#: the only thing that composes a dsh process, so naming the wrong one is a
#: mind with no runner rather than a mind with the wrong options.
#:
#: The boot value is kept for the pty pane, which caches its argv; the chat
#: path resolves it per turn through `dsh_profile()` so an edit from the
#: settings panel takes effect when the next turn spawns rather than at the
#: next container start — a profile that is not installed must fail where the
#: operator can still see what they typed.
DSH_PROFILE = str(RUNTIME.get("dsh_profile") or "hive")

#: The default when a mind's file names none.
DEFAULT_TURN_TIMEOUT_SECONDS = 1800.0


def turn_timeout(runtime: dict) -> float | None:
    """How long one turn may be silent, or None for no bound at all.

    Silent, not long (Daniel, 2026-12-05: "If nothing went wrong, we should
    not stop a good run"). The number used to bound the whole turn, which
    cannot tell a busy turn from a dead one: on 4 and 5 December the chief of
    staff was stopped six times at 900 seconds, one of them sixty-two commands
    into healthy work. `TurnProgress` is what the number is measured against.

    Zero is a deliberate choice and not a missing value: a mind would rather
    risk a hung request than be stopped at all. It is reported as `None`.

    The bound is the only automatic recovery from a model request that hangs
    rather than fails. Without it such a turn holds the conversation open,
    `in_flight` set and `/health` still reporting ok, until the gateway's own
    socket read expires and reports a stalled model as a mind that is
    unreachable — a remedy aimed at the network for a fault in neither.
    """
    raw = runtime.get("turn_timeout_seconds")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_TURN_TIMEOUT_SECONDS
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TURN_TIMEOUT_SECONDS
    if seconds != seconds or seconds == float("inf"):
        # Not a number a silence can be measured against. Bounded, as a typo is.
        return DEFAULT_TURN_TIMEOUT_SECONDS
    return None if seconds <= 0 else seconds


#: The longest a command's own limit is believed. The shell caps a command at
#: ten minutes; a line claiming more than an hour is a line not to hold a
#: stall check open on.
CALL_LIMIT_CEILING_SECONDS = 3600.0
#: How many finished commands a stop message names.
FINISHED_NAMED = 3
_CAPTION_NOISE = re.compile(r"[\x00-\x1f\x7f]+")


def _span(seconds: float) -> str:
    """A length of time in the words a person would use for it."""
    whole = max(int(round(seconds)), 0)
    if whole < 120:
        return f"{whole} second" + ("" if whole == 1 else "s")
    minutes = int(round(whole / 60))
    if minutes < 120:
        return f"{minutes} minutes"
    hours, rest = divmod(minutes, 60)
    return f"{hours} hours" + (f" {rest} minutes" if rest else "")


class TurnProgress:
    """What one turn has done, and whether it has stalled.

    A turn is stalled when nothing has come from the harness for the mind's
    limit: no output, no command starting and none finishing. A command that
    is still inside its own time limit holds that clock, so a ten-minute test
    run is not read as ten minutes of nothing. How long the turn has run is
    never the question.

    Made fresh for each turn and owned by it. A resident process outlives its
    turns, and a record kept on the process would have one turn's unfinished
    command answering for the next turn's silence.

    `reports_done` is whether this process says when a command ends. An older
    runner announces a call starting and nothing after, so its calls are
    counted as signs of life and never as something outstanding: waiting on a
    line that is never written would hold the clock for good.
    """

    def __init__(self, limit: float | None, *, reports_done: bool,
                 clock=time.monotonic) -> None:
        self.limit = limit
        self.reports_done = reports_done
        self._clock = clock
        self._last = clock()
        #: Calls announced and not yet ended: id -> (label, started, own limit).
        self._open: dict[str, tuple[str, float, float | None]] = {}
        self._finished: list[str] = []
        self._finished_count = 0
        self._started_count = 0
        self._last_started: str | None = None
        self._ended_at: float | None = None

    @staticmethod
    def _label(name: str, caption: Any) -> str:
        text = _CAPTION_NOISE.sub(" ", caption).strip() if isinstance(caption, str) else ""
        # A caption cut mid-character arrives as half of one, which the first
        # strict encoder downstream refuses - on the path reporting a failure.
        text = text.encode("utf-8", "ignore").decode("utf-8")
        return f'{name} ("{text[:160]}")' if text else name

    def output(self) -> None:
        """Anything the harness wrote that is not a command starting or ending."""
        self._last = self._clock()

    def call(self, call: dict) -> None:
        """A command started."""
        now = self._clock()
        self._last = now
        label = self._label(str(call.get("name") or "a command"), call.get("description"))
        self._started_count += 1
        self._last_started = label
        call_id = call.get("id")
        if not self.reports_done or not isinstance(call_id, str):
            return
        raw = call.get("limitMs")
        own: float | None = None
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and 0 < raw < float("inf"):
            own = min(raw / 1000.0, CALL_LIMIT_CEILING_SECONDS)
        self._open[call_id] = (label, now, own)

    def done(self, call_id: Any) -> None:
        """A command ended. One this turn never saw start is only a sign of life."""
        self._last = self._clock()
        seen = self._open.pop(call_id, None) if isinstance(call_id, str) else None
        if seen is None:
            return
        self._finished_count += 1
        self._finished = (self._finished + [seen[0]])[-FINISHED_NAMED:]

    def _quiet_since(self) -> float:
        held = [started + own for _, started, own in self._open.values() if own is not None]
        return max([self._last, *held])

    def remaining(self) -> float | None:
        """Seconds until this turn would count as stalled; None with no limit."""
        if self.limit is None:
            return None
        return self._quiet_since() + self.limit - self._clock()

    def stalled(self) -> bool:
        left = self.remaining()
        return left is not None and left <= 0

    def ended(self) -> None:
        """The harness closed its output. What is left is its process exiting."""
        self._ended_at = self._clock()

    def describe(self) -> str:
        """Why the turn was stopped: what it waited on, how long, what was done."""
        now = self._clock()
        if self._ended_at is not None:
            return ("The turn was stopped because the harness finished writing and its"
                    f" process then did not exit for {_span(now - self._ended_at)}."
                    " It left no report of the turn.")
        if self._open:
            label, started, own = min(self._open.values(), key=lambda entry: entry[1])
            waited = f"the command {label} was started {_span(now - started)} ago and never returned"
            if own is not None:
                waited += f", though its own limit is {_span(own)}"
        elif self.reports_done and self._started_count:
            # Every command it started is known to have ended, so the silence
            # is the model's.
            waited = (f"the model produced no output for {_span(now - self._last)}"
                      " after its last command finished")
        else:
            waited = f"nothing came from the harness for {_span(now - self._last)}"
            if self._last_started:
                waited += f"; the last thing it reported was starting the command {self._last_started}"
        if not self.reports_done and self._started_count:
            done = (f"It had started {self._started_count} command"
                    + ("" if self._started_count == 1 else "s")
                    + "; this harness build does not say which of them finished.")
        elif self._finished_count:
            done = (f"Before that it had finished {self._finished_count} command"
                    + ("" if self._finished_count == 1 else "s") + ", most recently "
                    + ", ".join(reversed(self._finished)) + ".")
        else:
            done = "It had finished no commands."
        return f"The turn was stopped because it stalled: {waited}. {done}"


def _wait_for_progress(progress: TurnProgress) -> float:
    """How long to wait for the next line before looking at the turn again."""
    left = progress.remaining()
    if left is None:
        return HEARTBEAT_SECONDS
    return min(HEARTBEAT_SECONDS, max(left, 0.01))


def live_runtime() -> dict:
    """This mind's runtime.yaml as it is on disk right now.

    The module-level `RUNTIME` is this mind's identity and its plumbing, read
    once because none of it can change under a running process. The three
    settings below are different: the console writes them into the same file
    while this process is serving, and a value read at import would mean every
    edit waited on a container restart — which is the per-instance fiddling the
    settings panel exists to end. A failed read falls back to the boot copy: a
    half-written file must not take a turn down.
    """
    try:
        loaded = yaml.safe_load(RUNTIME_PATH.read_text())
    except (OSError, yaml.YAMLError):
        return RUNTIME
    return loaded if isinstance(loaded, dict) else RUNTIME

#: The launcher. A container links the bind-mounted tree's own bin; a bare
#: invocation can point at it directly.
DSH_BIN = str(os.environ.get("DSH_BIN") or RUNTIME.get("dsh_bin") or "dsh")

TERMINALS = TmuxTerminals(NAME, SPAWN_DIR)

# session_id -> {"system_prompt": str, "model": str, "proc": Process | None, ...}
SESSIONS: dict[str, dict] = {}

#: One path segment of a dsh session artifact: everything outside this set is
#: escaped as ``~XXXX``.
_SAFE_SEGMENT_CHAR = re.compile(r"[A-Za-z0-9._-]")


def _setup_dsh_home() -> None:
    # Only a declared home is created, for the reason codex's is: an empty
    # per-mind default would report dsh installed on a mind that never had it.
    if not _DECLARED_DSH_HOME:
        return
    try:
        DSH_HOME.mkdir(parents=True, exist_ok=True)
    except OSError:
        # Off-container (test collection on the host) the container-absolute
        # path has no parent to create. dsh would fail loudly on spawn; a
        # missing directory at import time is not itself the failure.
        log.warning("Could not create DSH_HOME at %s", DSH_HOME)
    os.environ["DSH_HOME"] = str(DSH_HOME)


_setup_dsh_home()


def _encode_segment(raw: str) -> str:
    """Encode one session id the way dsh's JSONL backend does.

    Mirrors ``encodeSegment`` in
    ``packages/session/session-persistence-jsonl/src/format.ts``: safe
    characters pass through, everything else — ``~`` included, so the escape
    is injective — becomes ``~`` plus four uppercase hex digits.
    """
    if raw == "":
        raise ValueError("cannot encode an empty path segment")
    if raw == ".":
        return "~002E"
    if raw == "..":
        return "~002E~002E"
    out = []
    for unit in _utf16_units(raw):
        ch = chr(unit)
        if ch != "~" and _SAFE_SEGMENT_CHAR.fullmatch(ch):
            out.append(ch)
        else:
            out.append("~" + format(unit, "04X"))
    return "".join(out)


def _utf16_units(raw: str) -> list[int]:
    """The string as UTF-16 code units, which is what JavaScript iterates.

    ``charCodeAt`` walks code units, so an astral character is two escapes
    (``~D83D~DE00``) and not one (``~1F600``). A Python loop over characters
    would spell the same id differently and look in a directory dsh never wrote.
    """
    encoded = raw.encode("utf-16-le", errors="surrogatepass")
    return [encoded[i] | (encoded[i + 1] << 8) for i in range(0, len(encoded), 2)]


def _project_key(cwd: str) -> str:
    """The project directory name dsh groups a session under.

    Mirrors ``projectKey``: runs of ``/``, ``\\`` and ``:`` collapse to one
    ``-``, unsafe code units take the same ``~XXXX`` escape, leading dashes are
    stripped, and the result is wrapped in ``--`` and bounded.
    """
    if cwd == "":
        raise ValueError("cannot encode an empty project path")
    readable = []
    separator_run = False
    for ch in cwd:
        if ch in "/\\:":
            if not separator_run:
                readable.append("-")
            separator_run = True
        elif ch != "~" and _SAFE_SEGMENT_CHAR.fullmatch(ch):
            readable.append(ch)
            separator_run = False
        else:
            readable.append("~" + format(ord(ch), "04X"))
            separator_run = False
    slug = "".join(readable).lstrip("-") or "root"
    return f"--{slug[:251]}--"


def _session_persisted(conversation_id: str) -> bool:
    """Whether dsh holds this conversation on disk.

    On-disk truth, not in-process state: a mind restarted mid-conversation has
    an empty :data:`SESSIONS` and must still resume rather than create, and a
    volume restored without its sessions must create rather than resume.

    The test is the **log**, not its directory, because that is dsh's own test
    (``findLog``) and because the directory is created before the first log is
    written. A turn killed in that window would otherwise leave an empty
    directory that every later turn reads as "resumable", and dsh refuses a
    resume it cannot load — permanently, since nothing cleans the directory up.

    The project key is built from the *resolved* working directory: dsh records
    ``process.cwd()``, which node returns with symlinks resolved, so a spawn cwd
    naming a symlinked path would be filed under a key this probe never looks in.
    """
    directory = (
        DSH_HOME / "sessions" / _project_key(_spawn_cwd()) / _encode_segment(conversation_id)
    )
    return (directory / "session.jsonl.zstd").exists() or (directory / "session.jsonl").exists()


def _spawn_cwd() -> str:
    """The working directory a turn runs in, as dsh will record it."""
    try:
        return str(SPAWN_DIR.resolve())
    except OSError:
        # A path that cannot be resolved is still the one we will hand the
        # spawn; dsh will record whatever it resolves to and the probe will
        # agree with itself either way.
        return str(SPAWN_DIR)


def _conversation_flags(session_id: str) -> list[str]:
    """Flags binding one dsh process to one conversation id.

    A session on disk means the conversation has spoken before, so continue it.
    Nothing on disk means this is its first process, so declare the id. Either
    way the id is the gateway's. The surface refuses to substitute one branch
    for the other, which is why the choice is made here and made from disk.
    """
    if _session_persisted(session_id):
        return ["--resume", session_id]
    return ["--session-id", session_id]


def _terminal_context_file(context: str) -> Path | None:
    """Write one process-owned opening context for the interactive runner.

    Whitespace is nothing. dsh refuses a context file it cannot make a turn
    out of, and a refusal here is a dead pane: ``rotate-pty`` has already
    answered ``rotated: true`` and the gateway has already written the
    successor's id, so the rotation is recorded against a pane that exited.
    Writing no file instead brings the pane up unseeded, which the session row
    can recover.
    """
    if not context.strip():
        return None
    directory = DSH_HOME / "terminal-context"
    directory.mkdir(parents=True, exist_ok=True)
    handle, raw_path = tempfile.mkstemp(prefix="context-", suffix=".txt", dir=directory)
    path = Path(raw_path)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(context)
        path.chmod(0o600)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path


def _role_hooks_env(env: dict[str, str], timeout: float = 10.0) -> dict[str, str]:
    """The hooks file and grants file a dsh process is started with.

    Feature 10.18: the mind's own hooks, each gated by its roles, plus the
    role guard on every tool — written for every spawn, managed or not, so a
    mind given roles mid-conversation is already guarded. Raised when the
    gateway cannot say what the mind may use: the guard would have nothing
    to judge by, and a mind that cannot be held to its roles is not run.
    """
    source = hooks_config()
    return role_guard.prepare(
        DSH_HOME, source, env.get("MIND_ID") or NAME,
        env.get("COMMS_URL", ""), mind_key.resolve(env, "COMMS_BEARER_TOKEN"), timeout=timeout,
        # Story 10.18.15: the hooks and skills its roles name arrive here,
        # before the hooks file dsh is handed is written from the mind's own.
        on_grants=lambda grants: (role_files.provision(
            "dsh", DSH_HOME, grants, hooks_file=Path(source) if source else None, log=log,
            deadline=min(role_files.DEADLINE, timeout / 3)),
            hooks_config())[1])


def _patch_args() -> list[str]:
    """The mind's rendered agents overlay, when the skills render wrote one.

    Only when the file exists: dsh refuses a patch it cannot read, and a mind
    with no agents has nothing to overlay — so naming an absent file would be
    every turn failing over a feature nobody uses.
    """
    patch = DSH_HOME / "agents.patch.yml"
    return ["--patch", str(patch)] if patch.is_file() else []


def _terminal_argv(
    conversation_id: str, context_file: Path | None = None, *,
    context_as_turn: bool = False,
) -> list[str]:
    """The persistent DSH prompt loop hosted by one tmux pane.

    ``context_as_turn`` is how a staged rotation's seed gets answered. The
    runner queues an opening context by default, which is right for the
    standing context a fresh terminal opens on; a rotation's seed carries the
    message the user typed into the conversation this pane replaced, so queuing
    it would leave their question in the transcript with no reply coming.
    """
    cmd = [DSH_BIN, "--profile", DSH_PROFILE, *_patch_args(),
           *_conversation_flags(conversation_id), "--interactive"]
    if context_file is not None:
        cmd.extend(["--context-file", str(context_file)])
        if context_as_turn:
            cmd.append("--context-as-turn")
    return cmd


#: The environment the mind server composed for each live pane's conversation,
#: kept so a rotation — which arrives without it — respawns the pane sized the
#: same way it was opened.
PANE_CONVERSATION_ENV: dict[str, dict[str, str]] = {}


def _pane_env(
    model: str, client_ref: str | None, surface: str | None, surface_id: str | None,
    conversation_env: dict[str, str] | None = None, session_id: str = "",
    effort: str | None = None,
) -> dict[str, str]:
    """Environment the tmux pane needs for this conversation and model."""
    env = {k: str(v) for k, v in RUNTIME_ENV.items()}
    # The gateway's own row id for this conversation. A mind's `/end-session`
    # skill deletes that row, and until this was set no harness exported
    # anything it could resolve: claude and codex each export their own
    # conversation id and the skill matched it against the live list, and dsh
    # exports neither, so ending a session was simply impossible on a dsh
    # mind. The id is handed to this mind on every spawn — there is nothing to
    # look up and nothing to guess.
    if session_id:
        env["HIVE_SESSION_ID"] = session_id
    env.update(conversation_env or {})
    env.update(_model_env(model, _pane_window(
        model, (conversation_env or {}).get("HIVE_MODEL_CONTEXT_WINDOW"))))
    env.pop(EFFORT_ENV, None)
    env.update(_effort_env(effort))
    env["DSH_HOME"] = str(DSH_HOME)
    env["DSH_PERMISSION_MODE"] = _permission_mode()
    env["HIVE_SURFACE"] = "terminal"
    # Short: a pane opens inside the attach handler, on the event loop.
    env.update(_role_hooks_env({**os.environ, **env}, timeout=3.0))
    # The pane prints its own prompt and banner, and the interactive surface
    # ships to every dsh mind — so it reads the name from here rather than
    # carrying one mind's name in code every other install would be lying with.
    env["MIND_NAME"] = NAME
    if client_ref:
        env["CLIENT_REF"] = client_ref
    if surface:
        env["SURFACE"] = surface
    if surface_id:
        env["SURFACE_ID"] = surface_id
    return env


def _spawn_pty(
    *, session_id: str, model: str, conversation_id: str, cols: int, rows: int,
    harness_sid: str | None = None, client_ref: str | None = None,
    surface: str | None = None, surface_id: str | None = None,
    system_prompt: str = "", effort: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> tuple[Any, int]:
    """Attach to this session's DSH terminal, starting its pane if absent.

    ``system_prompt`` is a carry-forward comms is still holding — a switch's
    handover or a rotation's seed — and the pane answers it as its first user
    turn. With none, a conversation that has never spoken opens on its
    composed system prompt as queued standing context instead.
    """
    del harness_sid
    if not home_declared():
        raise PtyUnavailable("no dsh home declared for this mind")
    state = SESSIONS.get(session_id)
    if state is not None and state.get("in_flight"):
        raise PtyUnavailable("a chat turn is still running for this conversation")

    if extra_env:
        PANE_CONVERSATION_ENV[session_id] = dict(extra_env)
    pane_env = _pane_env(model, client_ref, surface, surface_id,
                         PANE_CONVERSATION_ENV.get(session_id), session_id, effort)
    context_file: Path | None = None
    as_turn = False
    if not TERMINALS.alive(session_id):
        standing = ""
        if not _session_persisted(conversation_id) and state is not None:
            standing = str(state.get("system_prompt") or "")
        if system_prompt.strip():
            # The soul still leads a conversation's first turn, the way the
            # chat path composes it; the handover is what gets answered.
            opening_context = (f"{standing}{transcript.SEPARATOR}{system_prompt}"
                               if standing else system_prompt)
            as_turn = True
        else:
            opening_context = standing
        context_file = _terminal_context_file(opening_context)
    try:
        TERMINALS.start(
            session_id,
            _terminal_argv(conversation_id, context_file,
                           context_as_turn=as_turn and context_file is not None),
            env_overrides=pane_env,
            cols=cols,
            rows=rows,
        )
    except Exception:
        if context_file is not None:
            context_file.unlink(missing_ok=True)
        raise
    proc, master_fd = TERMINALS.attach(
        session_id, env_overrides=pane_env, cols=cols, rows=rows,
    )
    log.info("Attached %s terminal session=%s pid=%d model=%s conversation=%s",
             NAME, session_id, proc.pid, model, conversation_id)
    log_event(log, "session.pty.spawned", mind_id=MIND_ID, mind_name=NAME,
              session_id=session_id, process_id=proc.pid, model=model,
              conversation_id=conversation_id)
    return proc, master_fd


def _rotate_pty(
    *, session_id: str, new_conversation_id: str, model: str = "", system_prompt: str = "",
    user_prompt: str = "", client_ref: str | None = None,
    surface: str | None = None, surface_id: str | None = None,
    effort: str | None = None,
) -> bool:
    """Respawn a live pane onto a fresh gateway-owned DSH conversation."""
    if not TERMINALS.alive(session_id):
        return False
    if not model:
        log.warning("Refusing to rotate session %s: no model to carry over", session_id)
        return False

    seed = user_prompt or system_prompt
    context_file = _terminal_context_file(seed)
    try:
        TERMINALS.respawn(
            session_id,
            # Keyed to the file, not to the seed: a whitespace-only seed wrote
            # no file, and asking the runner to answer a context that is not
            # there is refused — which would kill the pane this rotation is
            # supposed to keep alive.
            _terminal_argv(new_conversation_id, context_file,
                           context_as_turn=bool(user_prompt) and context_file is not None),
            env_overrides=_pane_env(model, client_ref, surface, surface_id,
                                    PANE_CONVERSATION_ENV.get(session_id), session_id,
                                    effort),
        )
    except Exception:
        if context_file is not None:
            context_file.unlink(missing_ok=True)
        raise
    log.info("Rotated DSH terminal %s onto %s", session_id, new_conversation_id)
    log_event(log, "session.pty.rotated", mind_id=MIND_ID, mind_name=NAME,
              session_id=session_id, conversation_id=new_conversation_id)
    return True


def transcript_path(
    conversation_id: str, harness_sid: str | None = None, session_id: str = "",
) -> Path | None:
    """Where this conversation's session log is, for a handover to read.

    dsh adopts the gateway's id, so the id names the log — compressed or not,
    whichever dsh wrote. None when it has written neither.
    """
    del harness_sid, session_id
    if not conversation_id:
        return None
    directory = DSH_HOME / "sessions" / _project_key(_spawn_cwd()) / _encode_segment(conversation_id)
    for name in ("session.jsonl.zstd", "session.jsonl"):
        if (directory / name).exists():
            return directory / name
    return None


#: The permission mode every spawn runs under, unless the mind names another.
#:
#: dsh's base bundle pins a fresh session to ``workspace-write`` with an
#: ``ask`` approval policy, and a per-turn harness has nobody to ask: there is
#: no pane, no prompt and no channel the request could travel on. So the
#: escalation is refused, and what reaches the operator is a shell call failing
#: ``SANDBOX_UNAVAILABLE`` and a write outside the spawn's own cwd failing
#: ``FS_SANDBOX_DENIED`` — reported as capabilities the model does not have,
#: when they are walls the deployment put up. A mind's boundary is its
#: container and the directories mounted into it, which is the same decision
#: the claude and codex minds already run under. A mind that wants confinement
#: anyway names ``permission_mode`` in its own ``runtime.yaml``.
DEFAULT_PERMISSION_MODE = "danger-full-access"

#: What the profile's ``apiKeyEnv`` names. Every mind's env block spells its
#: proxy credential differently; the route resolves one name, so the adapter
#: translates rather than asking every mind to be rewritten.
PROXY_KEY_ENV = "HIVE_PROXY_KEY"

#: The env names a mind's own block may carry its proxy credential under.
_PROXY_KEY_SOURCES = ("HIVE_PROVIDER_TOKEN", "MIND_PROXY_KEY", "MIND_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN", "DSH_API_KEY")

#: And its endpoint.
_PROXY_URL_SOURCES = ("DSH_PROXY_BASE_URL", "OLLAMA_BASE_URL", "OPENAI_BASE_URL",
                      "ANTHROPIC_BASE_URL")


def _permission_mode() -> str:
    """The sandbox and approval mode this mind's spawns run under."""
    return str(RUNTIME.get("permission_mode") or DEFAULT_PERMISSION_MODE)


# How often a turn in flight puts a byte on the gateway's socket. Comfortably
# inside comms' own no-data cap, which is ten minutes.
HEARTBEAT_SECONDS = 120.0


def dsh_profile() -> str:
    """The profile this turn's spawn composes itself from, read per turn."""
    return str(live_runtime().get("dsh_profile") or "hive")


def _goal_rounds(requested: object = None) -> int:
    """How many goal rounds this dispatch is driven for; 1 is a single turn.

    Only a dispatch that asks for a goal gets one — today the build
    orchestrator's. Rounds are not a property of the mind: the same mind is
    asked a question in one conversation and handed a build in another, and a
    person asking a question expects it answered once rather than the model
    carrying on talking to itself after it had already replied.

    The mind's own ``goal_rounds``, when its runtime.yaml declares one, is the
    most any dispatch may ask for. It arms nothing by itself.
    """
    try:
        rounds = int(requested)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 1
    if rounds <= 1:
        return 1
    try:
        cap = int(live_runtime().get("goal_rounds"))
    except (TypeError, ValueError):
        return rounds
    return max(1, min(rounds, cap))


def _stop_on_failed_call() -> bool:
    """Whether a failed tool call should end this mind's dispatch.

    A mind under test while the harness is still growing tools wants this on:
    the first failure is the result, the rounds after it are the same model
    working around the same gap, and the fix cannot reach a process that loaded
    its tool registry at spawn. Every other mind wants it off, which is the
    default — a failed call mid-conversation is something the model works
    around, not a reason to end the turn.

    Every failure counts, not only the ones the harness refuses outright. A
    `create` that wanted an empty file and a path spelled a second way both
    arrive as a tool failing at its job, and both are tools we owe the model.
    The report says which side turned the call away, so the run names where to
    look without costing the rounds that would have found out.
    """
    return bool(live_runtime().get("stop_on_failed_call") is True)


def _first_env(names: tuple[str, ...]) -> str:
    """The first of these names this mind's env block or environment carries.

    A container gets its key from compose; a bare-metal mind gets it from the
    ``env:`` block its spawns already apply. Reading both means one adapter
    serves either deployment.
    """
    for name in names:
        value = str(RUNTIME_ENV.get(name) or os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _declared(window: str | int | None) -> int | None:
    """A window as a positive count, or None for "nobody said"."""
    try:
        value = int(window)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


async def _turn_window(model: str, conversation_window: str | int | None) -> int | None:
    """The window this turn's model is served under.

    The conversation's own, when the mind server sized it for this
    conversation; otherwise this model's window as the inference proxy lists
    it for dsh, asked per turn so a model switched since the last turn is
    sized as itself. A failed lookup is None and is not remembered.
    """
    window = _declared(conversation_window)
    if window:
        return window
    try:
        return await models_api.context_window(RUNTIME_PATH, "dsh", model)
    except Exception:  # noqa: BLE001 — a listing that cannot be read is no window
        return None


def _pane_window(model: str, conversation_window: str | int | None) -> int | None:
    """`_turn_window` for the pane, which is started from synchronous code.

    Run on a thread of its own: the pane may be started from inside the
    server's event loop, which cannot run a second loop on its own thread.
    """
    window = _declared(conversation_window)
    if window:
        return window
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, _turn_window(model, None)).result()


#: The reasoning levels dsh knows, in escalation order. The hive profile reads
#: the level from the environment into its one provider route, so it is what
#: every model request of the process carries: the mind's and its sub-agents'.
EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
EFFORT_ENV = "DSH_REASONING_EFFORT"


def _effort_env(effort: object) -> dict[str, str]:
    """The conversation's reasoning effort as the hive profile reads it.

    Until 2026-11-24 the effort a conversation named was accepted here and
    dropped, so a dsh mind's model was never told how hard to think, and a
    sub-agent reviewing a plan spent 550,000 hidden reasoning tokens in
    seventy-five minutes. Nothing for an unset effort: the model keeps its
    own default, as on the other harnesses. Nothing for a word dsh does not
    know either, because the profile refuses one and a process that cannot
    read its profile does not start.
    """
    # A conversation that names no effort runs at the mind's own, when its
    # runtime.yaml names one (`default_effort`). Conversations are opened for
    # a mind by whoever briefs it, and none of them sets a level: without
    # this a coder's every build ran at the model's default, which is high.
    level = str(effort or RUNTIME.get("default_effort") or "").strip().lower()
    return {EFFORT_ENV: level} if level in EFFORT_LEVELS else {}


def _model_env(model: str, window: str | int | None) -> dict[str, str]:
    """The model, its provider route, that route's endpoint and its credential.

    The hive profile defaults nothing: these are what it reads. The model is
    the one the gateway resolved for this session from the mind's broker row;
    the endpoint and credential come from the mind's own ``runtime.yaml``.

    The credential is not optional. The inference proxy answers 401 without a
    bearer key, and ``llm-pi-ai`` refuses outright rather than falling back
    when a profile names a credential reference that resolves to nothing — so
    an unmapped key is every turn of this mind failing at its first model
    request.
    """
    env = {
        "DSH_MODEL": model,
        "DSH_PROXY_BASE_URL": _first_env(_PROXY_URL_SOURCES).rstrip("/"),
    }
    key = _first_env(_PROXY_KEY_SOURCES)
    if key:
        env[PROXY_KEY_ENV] = key
        env["HIVE_PROVIDER_TOKEN"] = key
    # Not optional either. The profile's one provider route lists no models, so
    # this number is what sizes the request, and it is the window of the model
    # this conversation is on right now. The mind's own file names none: one
    # number for every model is a threshold sized for room some of them do not
    # have. A model the proxy lists no window for cannot be
    # run: guessing one is how a conversation overflows without ever rotating.
    declared = _declared(window)
    if not declared:
        connection = RUNTIME.get("provider_connection") or {}
        if connection.get("kind") in {"openai", "anthropic"}:
            # Direct native routes use their installed pi-ai model catalog;
            # they are not dependent on proxy-only metadata extensions.
            return env
        raise RuntimeError(
            f"the inference proxy declares no context window for {model}; "
            "a model without one cannot be run"
        )
    env["DSH_MODEL_CONTEXT_WINDOW"] = str(declared)
    return env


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


async def _reap_proc(proc: asyncio.subprocess.Process | None) -> None:
    """Kill the dsh process group and wait for it to exit.

    The launcher is a node process that spawns tool and code-runtime children.
    Killing only the parent would orphan them to PID 1 (us). Spawning with
    ``start_new_session`` puts the whole turn in its own process group;
    ``killpg`` takes it down together. Safe when proc is None or already gone.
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
        log.warning("dsh pid %s did not exit within 5s of SIGKILL", proc.pid)


async def start_session(body: dict) -> Any:
    """Record this session from a gateway spawn payload; turns spawn later.

    ``opening_turn`` is a switch's handover, put in front of the next user
    message; ``conversation_env`` is what the mind server composed for this
    conversation and rides into every turn's environment.
    """
    # No default, on either field. The gateway mints the conversation id when
    # it writes the session row and resolves the model from this mind's broker
    # row; a mind inventing either has lost the one it was supposed to use,
    # and in dsh's case an invented id is a conversation nobody can find again.
    sid = str(body.get("session_id") or "").strip()
    # The conversation id, minted by comms when it wrote the session row and
    # carried on every spawn as `resume_sid`. It is not the row's own id: the
    # row is permanent and a rotation replaces the conversation under it, so a
    # harness running under the row id would resume the context a rotation
    # exists to drop and would report an id the gateway does not recognise.
    conversation_id = str(body.get("resume_sid") or "").strip()
    if not sid or not conversation_id:
        return JSONResponse(
            {"error": "session_id and resume_sid required — this mind mints no conversation ids"},
            status_code=400,
        )
    model = str(body.get("model") or "").strip()
    if not model:
        return JSONResponse(
            {"error": "model required — the gateway resolves it per session"},
            status_code=400,
        )
    if not home_declared():
        return JSONResponse({"error": "no dsh home declared for this mind"}, status_code=503)
    system_prompt_blocks = body.get("system_prompt_blocks") or ""
    surface_prompt = body.get("surface_prompt")
    # Spawn-env metadata for the rotation hook, which reads it to attribute the
    # rotation summary to the right (mind_id, client_ref) row.
    client_ref = body.get("client_ref") or ""
    surface = body.get("surface") or ""
    surface_id = body.get("surface_id") or ""
    if system_prompt_blocks and surface_prompt:
        full_prompt = f"{system_prompt_blocks}\n\n{surface_prompt}"
    else:
        full_prompt = surface_prompt or system_prompt_blocks
    # A re-POST of an existing session is ordinary: comms respawns on its own
    # restart, mid-turn, because its process table is empty while this process
    # and its running dsh turn are not. Assigning a fresh dict would clear
    # `in_flight` and the process handle, and the next message would put a
    # second dsh process on the same session log — whose colliding event
    # sequence numbers make the log unloadable, at which point dsh refuses
    # both resume and create and the conversation is dead for good. So the
    # declared fields are updated and the turn's own state is left alone.
    state = SESSIONS.setdefault(sid, {})
    state.update({
        "system_prompt": full_prompt,
        "conversation_id": conversation_id,
        "model": model,
        "client_ref": client_ref,
        "surface": surface,
        "surface_id": surface_id,
        "surface_label": chat_surface(body),
        "opening_turn": body.get("opening_turn") or "",
        "conversation_env": dict(body.get("conversation_env") or {}),
        "effort": body.get("effort") or None,
    })
    state.setdefault("proc", None)
    log.info("%s session %s initialised (model=%s conversation=%s persisted=%s)",
             NAME, sid, model, conversation_id, _session_persisted(conversation_id))
    log_event(log, "session.created", mind_id=MIND_ID, mind_name=NAME,
              session_id=sid, model=model, conversation_id=conversation_id)
    return {"session_id": sid, "mind_id": MIND_ID, "name": NAME,
            "status": "running", "model": model}


def _parse_report(lines: list[str]) -> dict | None:
    """The turn report out of a process's stdout, or None if it wrote none.

    The surface writes exactly one line of JSON carrying ``sessionId``. Any
    other stdout — a plugin's own chatter, a warning from node — is passed
    over rather than mistaken for the report, and a process that wrote no
    report at all says so by returning None.
    """
    # Scanned from the end: nothing else writes a report-shaped line, so this
    # only ever matters if the surface someday writes more than one, and the
    # last word is the right one then. No test distinguishes the two
    # directions, because nothing available can produce a second report.
    for line in reversed(lines):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and "sessionId" in parsed and "progress" not in parsed:
            return parsed
    return None


def _progress_frame(line: str) -> dict | None:
    """A goal-round progress line as an observer-only frame, or None.

    Observer-only because a chat surface wants the answer, not a running count:
    comms publishes the frame to the session event stream and does not pass it
    to the bot. What it is really for is the socket. A goal-driven dispatch is
    one HTTP response lasting an hour, and comms caps that socket on time since
    the last byte — so without something crossing it per round, every long run
    is read as a mind that stopped answering.
    """
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    progress = parsed.get("progress") if isinstance(parsed, dict) else None
    if not isinstance(progress, dict):
        return None
    return {"type": "goal_progress", "progress": progress, "_observer_only": True}


def _delta_frame(line: str) -> dict | None:
    """An assistant delta line as a streaming frame, or None.

    The runner writes one line per piece of assistant output as the model
    produces it. Translated into the Anthropic-shaped partial event the
    surfaces already read, because one vocabulary across the harnesses is what
    lets a surface render a streamed turn without knowing which harness is
    behind it — claude's own stdout already speaks this shape.

    Not observer-only: the whole point is that it reaches the chat surface.
    """
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    delta = parsed.get("delta") if isinstance(parsed, dict) else None
    if not isinstance(delta, dict):
        return None
    body = delta.get("text")
    if not isinstance(body, str) or not body:
        return None
    kind = delta.get("kind")
    if kind == "reasoning":
        inner = {"type": "thinking_delta", "thinking": body}
    elif kind == "text":
        inner = {"type": "text_delta", "text": body}
    else:
        # A kind this adapter has not grown yet. Relaying it as prose is how a
        # fragment of a tool call ends up spoken in the mind's voice; the
        # runner deliberately writes only the two kinds a reader wants.
        return None
    return {"type": "stream_event", "event": {
        "type": "content_block_delta", "index": 0, "delta": inner}}


def _tool_frame(line: str) -> dict | None:
    """A tool-call line as the assistant frame claude's own stream makes of
    one, or None.

    A mind that works without speaking writes no delta and no message, and
    the gateway counts a conversation as producing only while assistant
    blocks arrive: on 22 November a build forty steps into its work was
    dropped from the working list, read as hung and killed (Daniel: "any
    agent that is working, I want to see it"). The runner writes one
    ``{"tool": {"id", "name"}}`` line per call, and this is that call in the
    one vocabulary every surface and the gateway's feed already read.

    The input is empty because the runner sends none: a command is where a
    credential rides, and nothing downstream needs it to know work is moving.
    Not observer-only, because an observer-only frame moves neither the
    feed nor the session's last activity, which is the whole point.
    """
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    call = parsed.get("tool") if isinstance(parsed, dict) else None
    if not isinstance(call, dict):
        return None
    name = call.get("name")
    call_id = call.get("id")
    if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
        return None
    # The same three keys `_message_frame` refuses beside its own, for the
    # same reason: a report, a fragment or a round carrying a `tool` key is
    # still a report, a fragment or a round.
    if "sessionId" in parsed or "delta" in parsed or "progress" in parsed:
        return None
    return {"type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "tool_use", "id": call_id,
                                     "name": name, "input": {}}]}}


def _tool_call(line: str) -> dict | None:
    """What a tool-call line says about its call, or None.

    The frame `_tool_frame` makes carries no more than the name, because that
    is all a surface needs. The turn's own record wants the rest: the caption
    the model wrote for the call and the time limit the shell holds it to,
    which are what a stop message names.
    """
    if _tool_frame(line) is None:
        return None
    return json.loads(line.strip())["tool"]


def _tool_done(line: str) -> str | None:
    """The id of the call a `tool_done` line ends, or None for any other line."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    ended = parsed.get("tool_done") if isinstance(parsed, dict) else None
    if not isinstance(ended, dict):
        return None
    call_id = ended.get("id")
    return call_id if isinstance(call_id, str) and call_id else None


def _message_frame(line: str) -> dict | None:
    """A completed assistant message as a whole assistant frame, or None.

    Deltas keep the surface moving, but they carry no boundary: a mind that
    speaks, dispatches delegates and speaks again streams one run of prose,
    goes quiet for as long as the delegates take, and the reader is left with
    a message that stops mid-thought. Daniel's words for it: "your text just
    cuts off and it waits until the other agents finish".

    The runner writes one ``{"message": "..."}`` line per completed assistant
    message, and this is that boundary — a finished message, delivered while
    the turn carries on working. Not observer-only: reaching the chat surface
    is the whole point.
    """
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    body = parsed.get("message")
    if not isinstance(body, str) or not body:
        return None
    # `sessionId` is the turn report, which carries the final text and is
    # yielded once the turn ends; `delta` is a fragment and `progress` a
    # round. Any of the three with a `message` key beside it would be
    # delivered twice or rendered as a token.
    if "sessionId" in parsed or "delta" in parsed or "progress" in parsed:
        return None
    return {"type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": body}]}}


def _rotation_check_command() -> list[str] | None:
    """The mind's own rotation check, as the hook file dsh's bridge reads
    registers it for Stop."""
    path = hooks_config()
    if not path:
        return None
    try:
        config = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    hooks = config.get("hooks") if isinstance(config, dict) else None
    config_parent = Path(path).parent
    copied_scripts = [
        DSH_HOME / "hooks" / "rotation_check.py",
        MIND_DIR / ".dsh" / "hooks" / "rotation_check.py",
        config_parent / "hooks" / "rotation_check.py",
        # A hook file kept in the same folder as the scripts it registers.
        config_parent / "rotation_check.py",
    ]
    return failed_turn.rotation_check_command(
        (hooks or {}).get("Stop"), copied_scripts=copied_scripts,
    )


async def _check_failed_turn(state: dict, conversation_id: str, env: dict[str, str],
                             error_code: str) -> None:
    """dsh fires Stop only from a turn it ended itself. One that timed out, was
    killed, crashed or wrote no readable report fired none, and what it read
    before it stopped is in the conversation all the same."""
    await failed_turn.run(
        _rotation_check_command(), session_id=conversation_id,
        transcript=transcript_path(conversation_id), cwd=SPAWN_DIR,
        model=state.get("model") or "", error_code=error_code, env=env, log=log,
    )


def _no_text_diagnostic(report: dict) -> str:
    """What to show for a turn that completed without assistant text.

    A blank reply reads as the mind being broken. What the turn actually did —
    how it stopped, and what it did with its tools — is the thing worth
    showing, because on a local model the usual cause is tool calls emitted in
    a dialect the harness could not parse.
    """
    traffic = report.get("traffic") or {}
    parts = [f"No assistant text this turn (dsh stopped on: {report.get('outcome', 'unknown')})."]
    emitted = traffic.get("emitted") or 0
    if emitted:
        parts.append(
            f"The model emitted {emitted} tool call(s): "
            f"{traffic.get('succeeded') or 0} succeeded, "
            f"{traffic.get('failed') or 0} failed, "
            f"{traffic.get('unanswered') or 0} went unanswered."
        )
        by_tool = traffic.get("callsByTool") or {}
        if by_tool:
            parts.append("By tool: " + ", ".join(f"{k}={v}" for k, v in sorted(by_tool.items())))
    else:
        parts.append("It emitted no tool calls either.")
    error = report.get("error")
    if error:
        parts.append(f"Error: {error.get('code')}: {error.get('message')}")
    return "\n\n".join(parts)


async def _compose_turn_env(sid: str, state: dict) -> dict[str, str]:
    """The environment a dsh process for this conversation runs under.

    Raised rather than returned on failure: a mind whose own configuration
    cannot size a model request has nothing to run, and the callers say so out
    loud. Composed per turn because the window is asked of the proxy per turn,
    and compared against a resident process's own environment to decide whether
    that process still speaks for this conversation.
    """
    # The key file first: a key replaced since the last turn is the one this
    # turn's process is given, and a resident process whose composed
    # environment differs from this one is respawned on it.
    mind_key.refresh()
    env = mind_key.snapshot()
    env.update({k: str(v) for k, v in RUNTIME_ENV.items()})
    window = await _turn_window(
        state["model"],
        (state.get("conversation_env") or {}).get("HIVE_MODEL_CONTEXT_WINDOW"),
    )
    env.update(_model_env(state["model"], window))
    # Popped first: this starts from the mind server's own environment, and a
    # level left there would follow every conversation that names none.
    env.pop(EFFORT_ENV, None)
    env.update(_effort_env(state.get("effort")))
    env["HIVE_SESSION_ID"] = sid
    env["DSH_HOME"] = str(DSH_HOME)
    env["DSH_PERMISSION_MODE"] = _permission_mode()
    env.update(await asyncio.to_thread(_role_hooks_env, env))
    # HIVE_SURFACE is set, or cleared: never one inherited from the
    # container's own env.
    env.pop("HIVE_SURFACE", None)
    for key, name in (("client_ref", "CLIENT_REF"), ("surface", "SURFACE"),
                      ("surface_id", "SURFACE_ID"), ("surface_label", "HIVE_SURFACE")):
        if state.get(key):
            env[name] = state[key]
    env.update(state.get("conversation_env") or {})
    log.debug("%s session %s: turn environment composed", NAME, sid)
    return env


def _turn_frames(sid: str, state: dict, conversation_id: str, report: dict) -> Any:
    """The frames a completed turn report produces, in order.

    One generator for both dispatch shapes: a resident turn and a goal run
    report the same way, and a second copy of this is how the two drift until
    only one of them records the traffic.
    """
    yield {"type": "dsh_report", "session_id": sid, "report": report,
           "_observer_only": True}

    text = str(report.get("text") or "")
    # Still written when the turn already streamed every word of it. The chat
    # surfaces drop a buffered copy of prose they have already shown — that
    # mechanism predates this harness and claude relies on it — and the frame is
    # the only thing comms accumulates into the turn ledger. Withholding it put
    # the answer on the screen and left the session's own history holding the
    # question and no reply, which `/history`, the rotation carry-forward and
    # the late-turn merge all read.
    yield {
        "type": "assistant",
        "message": {"role": "assistant", "content": [
            {"type": "text", "text": text if text else _no_text_diagnostic(report)}
        ]},
    }

    outcome = str(report.get("outcome") or "unknown")
    traffic = report.get("traffic") or {}
    error = report.get("error")
    # `completed` is the only outcome that is not a failure. Everything else —
    # a refusal, an error, max-tokens, a reason this harness has not grown yet
    # — is reported under its own name rather than flattened, because the stop
    # reason is the measurement and `max-tokens` in particular is the context
    # ceiling rather than a crash.
    log_event(log, "turn.completed", mind_id=MIND_ID, mind_name=NAME, session_id=sid,
              model=state["model"], stop_reason=outcome,
              error_code=(error or {}).get("code"),
              tools_emitted=traffic.get("emitted"),
              tools_succeeded=traffic.get("succeeded"),
              tools_failed=traffic.get("failed"),
              tools_unanswered=traffic.get("unanswered"),
              turns=report.get("turns"), goal_phase=report.get("goalPhase"))
    transcript.settle_opening_turn(state, ok=outcome == "completed")
    result: dict[str, Any] = {
        "type": "result",
        "session_id": str(report.get("sessionId") or conversation_id),
        "stop_reason": outcome,
        "traffic": traffic,
        "is_error": outcome != "completed",
    }
    # Reported beside the tally rather than folded into it: a build that stopped
    # at round two of forty and one that burned all forty are different
    # failures, and the tally alone cannot tell them apart.
    if report.get("turns") is not None:
        result["turns"] = report["turns"]
    if report.get("goalPhase") is not None:
        result["goal_phase"] = report["goalPhase"]
    # A goal run dsh ended because the conversation reached its threshold.
    # The objective and the rounds it had left are what the gateway needs to
    # carry the goal onto a fresh conversation — dsh never rotates itself.
    if isinstance(report.get("goal"), dict):
        result["goal"] = report["goal"]
    if error:
        result["error_code"] = error.get("code")
        result["error"] = error.get("message")
        # One code for an overflow on every harness, whatever words the
        # provider used; the gateway rotates on it and never reads the text.
        if context_overflow.is_overflow(error.get("code"), error.get("message")):
            result["error_code"] = context_overflow.CONTEXT_WINDOW_EXCEEDED
    yield result


# --------------------------------------------------------------- the resident

#: How long a resident process has to announce itself before the turn that
#: spawned it reports a harness that would not start. Generous because this is
#: a node process loading a profile and a plugin tree, and a boot slower than
#: this is still a boot — but bounded, because a turn waiting on a readiness
#: line that is never coming is a conversation with no reply and no reason.
RESIDENT_READY_SECONDS = 120.0

class _Resident:
    """One dsh process holding this conversation open across many turns.

    The adapter used to spawn a process per turn, which is why a background
    child died the moment the turn that dispatched it closed: the child's
    parent was the turn. Daniel's words for the result — he asks for three
    tasks, gets a token or two, then nothing until all three finish and
    everything arrives at once.

    So one process per conversation instead. Turns are written to its stdin as
    JSON lines, its stdout is read by one task for the life of the process, and
    a message it writes while no turn is in flight is an unsolicited turn —
    which is what a settled background job produces, and what there was
    previously no process alive to hear.
    """

    def __init__(self, proc: Any, mode: str, env: dict[str, str]) -> None:
        self.proc = proc
        self.mode = mode
        #: The environment it was spawned under. A turn whose composed
        #: environment differs — a surface switch, a re-sized window — needs a
        #: process that was told, so the comparison decides a respawn.
        self.env = env
        self.ready: asyncio.Future = asyncio.get_running_loop().create_future()
        #: Whether this process says when a command ends. Read from its own
        #: ready line: runners differ by host, and one that never writes the
        #: line must not be waited on for it.
        self.reports_done = False
        #: Whether this process says which request a tool line belongs to,
        #: read from the same line. The adapter loads when a mind restarts
        #: and the runner changes when the harness is rebuilt, so the two do
        #: not switch together: a runner that tags nothing is still heard.
        self.tags_owner = False
        #: The turn each id is waiting on. A dict rather than a single slot
        #: because the report is matched by the id that asked for it, and a
        #: report arriving for a turn that has already given up must not be
        #: delivered to the next one.
        self.waiting: dict[str, asyncio.Queue] = {}
        #: The turn in flight, for the lines that carry no id of their own —
        #: deltas, and the runner's complaint about a line it could not read.
        self.current: asyncio.Queue | None = None
        self.reader: asyncio.Task | None = None
        self.pgid: int | None = None
        #: Whether the composed prompt still has to ride in. A process that
        #: created the conversation opened it empty, so its first turn carries
        #: the system prompt the way a one-shot's first turn does.
        self.needs_prompt = mode == "create"
        #: What it refused to start for, when it refused.
        self.refusal: dict | None = None
        #: Why its output stopped being readable, when it did. Shown to the
        #: operator with the no-report sentence, because a turn that produced
        #: nothing is otherwise indistinguishable from a quiet model.
        self.unreadable: str | None = None

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None


def _resident_dispatch(line: str) -> dict | None:
    """What one line from a resident process is, or None for anything else.

    Pulled out of the reader so the routing can be read and tested without a
    process: every line the runner writes is one of eight things, and which one
    decides whether it reaches the turn that is waiting, the turn that asked
    for it by id, or Daniel directly because nobody asked at all.
    """
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if isinstance(parsed.get("ready"), dict):
        return {"kind": "ready", "ready": parsed["ready"]}
    # The report, first of the message-shaped lines: it carries the final text
    # beside `sessionId`, and reading it as a message would deliver the answer
    # twice.
    if "sessionId" in parsed and "progress" not in parsed:
        return {"kind": "report", "id": parsed.get("id"), "report": parsed}
    if isinstance(parsed.get("refused"), str):
        return {"kind": "refused", "detail": parsed["refused"]}
    delta = _delta_frame(text)
    if delta is not None:
        return {"kind": "frame", "id": parsed.get("id"), "frame": delta}
    if parsed.get("unsolicited") is True and isinstance(parsed.get("message"), str):
        # Nobody is waiting for this. It is the mind speaking of its own
        # accord, which on this harness means a background child settled and
        # dsh opened a turn on the idle owner to report it.
        return {"kind": "unsolicited", "text": parsed["message"]}
    message = _message_frame(text)
    if message is not None:
        return {"kind": "frame", "id": parsed.get("id"), "frame": message}
    call = _tool_frame(text)
    if call is not None:
        return {"kind": "frame", "id": parsed.get("id"), "frame": call,
                "call": _tool_call(text), "requires_owner": True,
                "unsolicited": parsed.get("unsolicited") is True}
    ended = _tool_done(text)
    if ended is not None:
        return {"kind": "tool_done", "id": parsed.get("id"), "call_id": ended,
                "requires_owner": True, "unsolicited": parsed.get("unsolicited") is True}
    progress = _progress_frame(text)
    if progress is not None:
        return {"kind": "frame", "id": parsed.get("id"), "frame": progress}
    return None


def _buffer_unsolicited(state: dict, text: str) -> bool:
    """Hand an unsolicited turn to this mind's surface, or say it cannot be.

    The buffer is drained by `GET /proactive`, which the mind's own surface
    polls — the same path claude's idle drain has always used, and the reason
    this adapter composes the session's surface and ref into the same keys.
    """
    # The keys `proactive_chat_id` reads, composed from the ones this adapter
    # keeps. The surface decides whether a ref can take a delivery at all: a
    # Discord snowflake is nineteen digits and `int()` takes it without
    # complaint, which is how one mind's unsolicited turn was posted at a
    # Telegram chat id that did not exist, sixty times over three hours.
    chat_id = proactive_chat_id({
        "surface": state.get("surface_label") or state.get("surface") or "",
        "chat_id": state.get("client_ref"),
    })
    if chat_id is None:
        # The last copy. The harness has already let go of this text and the
        # buffer is process memory, so a surface with nowhere to deliver it
        # means this record is the only place it will ever exist.
        log.warning("%s: undeliverable unsolicited turn (surface %r): %s",
                    NAME, state.get("surface"), text)
        return False
    PROACTIVE_BUFFER.append({"chat_id": chat_id, "text": text})
    log_event(log, "proactive.buffered", mind_name=NAME,
              surface=state.get("surface") or "", client_ref=chat_id,
              content_chars=len(text))
    return True


async def _resident_reader(resident: _Resident, state: dict) -> None:
    """Read one resident process's stdout for the life of the process.

    One reader, not one per turn, because the window this whole feature exists
    to cover is the one between turns: a per-turn reader is deaf exactly when a
    settled background child speaks.
    """
    stdout = resident.proc.stdout
    while True:
        try:
            raw = await stdout.readline()
        except ValueError as exc:
            # A line past the stream limit, which the reader discards. Ending
            # here rather than reading on: what was discarded was part of a
            # line, so every byte after it may be the tail of a frame this
            # reader cannot place, and a report assembled from one is worse
            # than no report. Retrying also live-locks a stream that keeps
            # raising, which is this process, not a turn.
            log.error("%s: unreadable resident output: %s", NAME, exc)
            resident.unreadable = str(exc)
            break
        if not raw:
            break
        line = raw.decode(errors="replace")
        routed = _resident_dispatch(line)
        if routed is None:
            continue
        kind = routed["kind"]
        if kind == "ready":
            if not resident.ready.done():
                reports = routed["ready"].get("reports")
                resident.reports_done = isinstance(reports, list) and "tool_done" in reports
                resident.tags_owner = isinstance(reports, list) and "tool_owner" in reports
                resident.ready.set_result(routed["ready"])
            continue
        if kind == "report":
            turn_id = routed["id"]
            queue = resident.waiting.get(turn_id) if turn_id else None
            if queue is not None:
                queue.put_nowait(routed)
                continue
            # A report with no id is the runner refusing to start at all —
            # no model, or a conversation it was told to continue and could
            # not find. It belongs to the spawn, not to a turn.
            if not resident.ready.done():
                resident.refusal = (routed["report"].get("error") or {})
                resident.ready.set_result(None)
                continue
            log.warning("%s: resident report for unknown turn %r", NAME, turn_id)
            continue
        if kind == "unsolicited":
            _buffer_unsolicited(state, routed["text"])
            continue
        turn_id = routed.get("id")
        if routed.get("requires_owner"):
            # A resident spans turns and idle/background work. Only the outer
            # request id owns a tool; its nested call id cannot identify a turn.
            if routed.get("unsolicited"):
                # Said by the runner to be nobody's: a background job's or an
                # outlived delegate's. Not a fault, and not any turn's progress.
                continue
            if turn_id is None and not resident.tags_owner:
                # A runner from before tool lines were tagged. Dropping its
                # lines would leave every turn without progress, and a mind
                # working through commands in silence would be stopped as
                # stalled. It is heard as it always was, by the turn in hand.
                queue = resident.current
                if queue is not None:
                    queue.put_nowait(routed)
                continue
            # From a runner that tags, an untagged or unknown owner is
            # ambiguous, and is nobody's rather than the current turn's.
            queue = resident.waiting.get(turn_id) if isinstance(turn_id, str) and turn_id else None
            if queue is None:
                log.warning("%s: resident tool event without a pending request owner", NAME)
                continue
        elif turn_id is not None:
            queue = resident.waiting.get(turn_id) if isinstance(turn_id, str) else None
        else:
            # Preserve the resident's legacy untagged prose/progress/refusal path.
            queue = resident.current
        if queue is not None:
            queue.put_nowait(routed)
    # EOF: the process is gone. Anything waiting on it is waiting for nothing.
    if not resident.ready.done():
        resident.ready.set_result(None)
    for queue in list(resident.waiting.values()):
        queue.put_nowait({"kind": "closed"})


async def _stop_resident(state: dict) -> None:
    """End this conversation's resident process, leaving the conversation.

    dsh's session lives on disk, so the process is the only thing lost: the
    next turn resumes the same conversation in a new one.
    """
    resident: _Resident | None = state.pop("resident", None)
    if resident is None:
        return
    reader = resident.reader
    if resident.proc.stdin is not None:
        try:
            resident.proc.stdin.close()
        except (OSError, RuntimeError):
            pass
    await _reap_proc(resident.proc)
    if reader is not None:
        reader.cancel()
        try:
            await reader
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
    for queue in list(resident.waiting.values()):
        queue.put_nowait({"kind": "closed"})


async def _spawn_resident(sid: str, state: dict, env: dict[str, str]) -> Any:
    """Start the process this conversation's turns are written to.

    Returns the resident, or the error dict the turn reports instead. The
    create-or-continue decision is the same one a one-shot made and is made the
    same way, from disk: an invented create answers in a conversation with no
    history and leaves the one that was meant unfindable.
    """
    conversation_id = state["conversation_id"]
    flags = _conversation_flags(conversation_id)
    cmd = [DSH_BIN, "--profile", dsh_profile(), *_patch_args(), *flags, "--resident"]
    if _stop_on_failed_call():
        # Per process here rather than per turn, because the flag is per mind:
        # it says this is a mind under test, and a mind under test is one for
        # the life of its conversation.
        cmd.append("--stop-on-failed-call")
    log.info("%s session %s: spawning resident dsh (%s %s)",
             NAME, sid, flags[0], conversation_id)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=10 * 1024 * 1024,
            env=env,
            cwd=str(SPAWN_DIR),
            start_new_session=True,
        )
    except OSError as exc:
        # The launcher is not on PATH, or the working directory is gone.
        log.error("%s session %s: could not spawn %s: %s", NAME, sid, DSH_BIN, exc)
        return {"code": "HARNESS_NOT_SPAWNED",
                "message": f"The harness could not be started: {exc}"}
    resident = _Resident(proc, "resume" if flags[0] == "--resume" else "create", env)
    # Captured while the leader is alive: once it is reaped its pgid cannot be
    # looked up, and the group is what has to be signalled.
    try:
        resident.pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError):
        resident.pgid = None
    state["resident"] = resident
    resident.reader = asyncio.ensure_future(_resident_reader(resident, state))
    try:
        async with asyncio.timeout(RESIDENT_READY_SECONDS):
            ready = await asyncio.shield(resident.ready)
    except TimeoutError:
        log.error("%s session %s: resident dsh never reported ready", NAME, sid)
        await _stop_resident(state)
        return {"code": "HARNESS_NOT_READY",
                "message": "The harness started but never reported a conversation"
                           f" within {int(RESIDENT_READY_SECONDS)} seconds."}
    if ready is None:
        refusal = resident.refusal or {}
        unreadable = resident.unreadable
        if not refusal and not unreadable and proc.stderr is not None:
            # A process that died before announcing itself said why on stderr,
            # and nothing else will: the operator who has to fix a launcher
            # that will not boot is the one person this message reaches.
            try:
                unreadable = (await proc.stderr.read()).decode(
                    errors="replace").strip()[-2000:] or None
            except (OSError, ValueError):
                unreadable = None
        await _stop_resident(state)
        code = str(refusal.get("code") or "NO_TURN_REPORT")
        detail = str(refusal.get("message") or unreadable
                     or "the harness exited before reporting a turn")
        log.error("%s session %s: resident dsh refused to start (%s) %s",
                  NAME, sid, code, detail)
        return {"code": code, "message": f"The harness refused this conversation: {detail}"}
    log.info("%s session %s: resident dsh ready (%s)", NAME, sid, ready)
    return resident


async def _live_resident(sid: str, state: dict, env: dict[str, str]) -> Any:
    """The resident process for this conversation, started if there is none.

    A process spawned under a different environment is replaced rather than
    reused: the surface a turn is answered on, and the window a request is
    sized by, are both in that environment, and a conversation picked up on
    another surface would otherwise keep answering to the first one.
    """
    resident: _Resident | None = state.get("resident")
    if resident is not None and not resident.alive:
        await _stop_resident(state)
        resident = None
    if resident is not None and resident.env != env:
        log.info("%s session %s: respawning resident dsh, its environment moved", NAME, sid)
        await _stop_resident(state)
        resident = None
    if resident is not None:
        return resident
    return await _spawn_resident(sid, state, env)


async def _run_resident_turn(sid: str, state: dict, content: str, env: dict[str, str]) -> Any:
    """Write one turn to this conversation's resident process and stream it."""
    conversation_id = state["conversation_id"]
    started = await _live_resident(sid, state, env)
    if not isinstance(started, _Resident):
        yield {
            "type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": started["message"]}]},
        }
        yield {"type": "result", "session_id": conversation_id,
               "stop_reason": "not-spawned", "is_error": True,
               "error_code": started["code"], "error": started["message"]}
        return
    resident = started

    message = transcript.with_opening_turn(state, content)
    task = (f"{state['system_prompt']}\n\n---\n\n{message}"
            if resident.needs_prompt else message)
    turn_id = uuid.uuid4().hex
    queue: asyncio.Queue = asyncio.Queue()
    resident.waiting[turn_id] = queue
    resident.current = queue

    report: dict | None = None
    timed_out = False
    stopped_because = ""
    # Resolved now rather than at import: the console writes this value into
    # the file while this process is serving, and a bound read at boot would
    # mean every edit waited on a container restart.
    progress = TurnProgress(turn_timeout(live_runtime()),
                            reports_done=resident.reports_done)
    try:
        stdin = resident.proc.stdin
        if stdin is None:
            raise BrokenPipeError("the resident process has no stdin")
        stdin.write((json.dumps({"id": turn_id, "turn": task}) + "\n").encode())
        await stdin.drain()
        resident.needs_prompt = False
        beat = time.monotonic()
        while True:
            try:
                routed = await asyncio.wait_for(queue.get(), _wait_for_progress(progress))
            except (TimeoutError, asyncio.TimeoutError):
                if progress.stalled():
                    timed_out = True
                    stopped_because = progress.describe()
                    log.error("%s session %s: %s", NAME, sid, stopped_because)
                    break
                if time.monotonic() - beat < HEARTBEAT_SECONDS:
                    # Woken early to look at the silence, not for a beat.
                    continue
                beat = time.monotonic()
                # Nothing has crossed the socket for a heartbeat. comms
                # caps the response on time since the last byte, and a
                # turn that thinks for longer than that is otherwise read
                # as a mind that stopped answering.
                yield {"type": "turn_heartbeat", "_observer_only": True,
                       "session_id": conversation_id}
                continue
            kind = routed["kind"]
            if kind == "frame":
                if routed.get("call") is not None:
                    progress.call(routed["call"])
                else:
                    progress.output()
                yield routed["frame"]
                continue
            if kind == "tool_done":
                progress.done(routed["call_id"])
                continue
            if kind == "refused":
                # The runner could not read the line this adapter wrote,
                # which is this adapter's fault and not the model's.
                log.error("%s session %s: resident refused the turn request: %s",
                          NAME, sid, routed["detail"])
                break
            if kind == "closed":
                # The process ended without reporting this turn. Waiting
                # longer cannot tell that from a model with nothing to say.
                break
            if kind == "report":
                report = routed["report"]
                break
    except (BrokenPipeError, ConnectionResetError, OSError) as exc:
        log.error("%s session %s: could not write the turn to resident dsh: %s",
                  NAME, sid, exc)
    finally:
        resident.waiting.pop(turn_id, None)
        if resident.current is queue:
            resident.current = None

    if timed_out:
        # The process goes with the turn. It is holding a model request this
        # turn has stopped waiting for, and a later turn sharing a process
        # still working on an abandoned one is two turns in one conversation.
        await _stop_resident(state)
        await _check_failed_turn(state, conversation_id, env, "TURN_TIMEOUT")
        yield {
            "type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": stopped_because}]},
        }
        yield {"type": "result", "session_id": conversation_id,
               "stop_reason": "timeout", "is_error": True,
               "error_code": "TURN_TIMEOUT"}
        return

    if report is None:
        await _stop_resident(state)
        if state.get("killed"):
            # Stopped on purpose — a kill, or a release to another surface.
            # The crash sentence below would read as the harness falling over.
            await _check_failed_turn(state, conversation_id, env, "TURN_KILLED")
            yield {"type": "result", "session_id": conversation_id,
                   "stop_reason": "stopped", "is_error": False}
            return
        detail = resident.unreadable or ""
        if not detail and resident.proc.stderr is not None:
            try:
                detail = (await resident.proc.stderr.read()).decode(errors="replace").strip()[-2000:]
            except (OSError, ValueError):
                detail = ""
        log.error("%s session %s: resident dsh wrote no turn report (rc=%s) %s",
                  NAME, sid, resident.proc.returncode, detail)
        await _check_failed_turn(state, conversation_id, env, "NO_TURN_REPORT")
        yield {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{
                "type": "text",
                "text": "The harness exited without reporting a turn"
                        f" (exit {resident.proc.returncode})."
                        + (f"\n\n{detail}" if detail else ""),
            }]},
        }
        yield {"type": "result", "session_id": conversation_id,
               "stop_reason": "no-report", "is_error": True}
        return

    for frame in _turn_frames(sid, state, conversation_id, report):
        yield frame


async def _run_one_shot_turn(sid: str, state: dict, content: str,
                             env: dict[str, str], rounds: int) -> Any:
    """Run one goal dispatch as its own process, and stream it.

    A goal run is not a chat turn: the runner refuses `--goal-rounds` in a
    resident process, and two processes sharing one session store write
    colliding event sequence numbers — a log dsh then refuses to load for
    either resume or create, which ends the conversation permanently. So this
    is the one shape that still owns a process, and the resident one is stopped
    before it starts rather than left beside it.
    """
    conversation_id = state["conversation_id"]
    flags = _conversation_flags(conversation_id)
    message = transcript.with_opening_turn(state, content)
    task = message if flags[0] == "--resume" else f"{state['system_prompt']}\n\n---\n\n{message}"

    # The task travels in a file: MAX_ARG_STRLEN caps one argv entry at 128 KiB
    # regardless of total command-line room, and a composed prompt plus a turn
    # goes past it. The surface deletes nothing, so this process owns the file.
    handle, task_path = tempfile.mkstemp(prefix="dsh-turn-", suffix=".txt")
    objective_path: str | None = None
    returncode: int | None = None
    #: The read in flight on the process's stdout, kept where the `finally`
    #: below can see it whichever way this turn ends.
    reading: asyncio.Task[bytes] | None = None
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as fh:
            fh.write(task)

        # The rotation check answers a goal round's Stop on stdout, which dsh
        # reads to end the run before a round the conversation has no room for.
        # It does that only when it knows it is in one.
        env = dict(env)
        env["HIVE_GOAL_RUN"] = "1"
        # The objective travels separately from the task. A conversation's
        # first turn is the composed system prompt and the message together,
        # and the round driver quotes the objective into every round — so a
        # goal armed with the task would spend the context window on forty
        # copies of a soul. It travels in a file for the same reason the task
        # does: MAX_ARG_STRLEN caps one argv entry at 128 KiB.
        obj_handle, objective_path = tempfile.mkstemp(prefix="dsh-goal-", suffix=".txt")
        with os.fdopen(obj_handle, "w", encoding="utf-8") as fh:
            fh.write(content)
        goal_flags = ["--goal-rounds", str(rounds), "--goal-objective-file", objective_path]
        if _stop_on_failed_call():
            goal_flags.append("--stop-on-failed-call")
        cmd = [DSH_BIN, "--profile", dsh_profile(), *_patch_args(), *flags, *goal_flags,
               "--task-file", task_path]
        log.info("%s session %s: spawning dsh goal run (%s %s, %s rounds)",
                 NAME, sid, flags[0], conversation_id, rounds)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=10 * 1024 * 1024,
                env=env,
                cwd=str(SPAWN_DIR),
                start_new_session=True,
            )
        except OSError as exc:
            # The launcher is not on PATH, or the working directory is gone.
            # A spawn that never started is its own failure and is reported as
            # one: a stream that ends with no frames at all reaches the gateway
            # as a turn that produced nothing, which is the remedy for a quiet
            # model applied to a mind whose harness is not installed.
            log.error("%s session %s: could not spawn %s: %s", NAME, sid, DSH_BIN, exc)
            yield {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{
                    "type": "text",
                    "text": f"The harness could not be started: {exc}",
                }]},
            }
            yield {"type": "result", "session_id": conversation_id,
                   "stop_reason": "not-spawned", "is_error": True,
                   "error_code": "HARNESS_NOT_SPAWNED", "error": str(exc)}
            return
        state["proc"] = proc
        # Captured while the leader is alive: once it is reaped its pgid cannot
        # be looked up, and the group is what has to be signalled.
        try:
            pgid = os.getpgid(proc.pid)
        except (ProcessLookupError, PermissionError):
            pgid = None

        lines: list[str] = []
        stderr = b""
        timed_out = False
        stopped_because = ""
        # Resolved now rather than at import: the console writes this value
        # into the file while this process is serving, and a bound read at
        # boot would mean every edit waited on a container restart. A
        # one-shot process has no ready line, and needs none: the runner that
        # first wrote a command's start in this mode is the one that first
        # wrote its end, so a start seen here is one whose end will follow.
        progress = TurnProgress(turn_timeout(live_runtime()), reports_done=True)
        beat = time.monotonic()
        try:
            if proc.stdout is not None:
                # Read with a heartbeat rather than a plain async-for. This
                # harness writes nothing until a turn or a goal round ends,
                # and comms caps the response socket on time since the last
                # byte — so a turn that thinks for longer than that is read
                # as a mind that stopped answering, and aborting the response
                # kills this process group with the work still going. The
                # read task is awaited rather than cancelled on each tick,
                # because cancelling a readline mid-line loses the line.
                while True:
                    if reading is None:
                        reading = asyncio.ensure_future(proc.stdout.readline())
                    done, _ = await asyncio.wait(
                        {reading}, timeout=_wait_for_progress(progress))
                    if not done:
                        if progress.stalled():
                            raise TimeoutError
                        if time.monotonic() - beat < HEARTBEAT_SECONDS:
                            continue
                        beat = time.monotonic()
                        yield {"type": "turn_heartbeat", "_observer_only": True,
                               "session_id": conversation_id}
                        continue
                    raw_line = reading.result()
                    reading = None
                    if not raw_line:
                        break
                    decoded = raw_line.decode(errors="replace")
                    lines.append(decoded)
                    delta = _delta_frame(decoded)
                    if delta is not None:
                        progress.output()
                        yield delta
                        continue
                    message_frame = _message_frame(decoded)
                    if message_frame is not None:
                        progress.output()
                        yield message_frame
                        continue
                    call_frame = _tool_frame(decoded)
                    if call_frame is not None:
                        progress.call(_tool_call(decoded) or {})
                        yield call_frame
                        continue
                    ended = _tool_done(decoded)
                    if ended is not None:
                        progress.done(ended)
                        continue
                    frame = _progress_frame(decoded)
                    if frame is not None:
                        progress.output()
                        yield frame
            # The output has ended, so what is left is the process
            # letting go. One that never does is silent in the same sense.
            progress.ended()
            async with asyncio.timeout(progress.limit):
                if proc.stderr is not None:
                    stderr = await proc.stderr.read()
                returncode = await proc.wait()
        except TimeoutError:
            if _parse_report(lines) is not None:
                # The turn was reported and only the process lingered: a
                # child holding the pipe open, say. The report is the answer,
                # and discarding it would call a finished turn a stalled one.
                log.warning("%s session %s: dsh reported its turn and then did not exit;"
                            " the report stands and the process is killed", NAME, sid)
            else:
                timed_out = True
                stopped_because = progress.describe()
                log.error("%s session %s: %s", NAME, sid, stopped_because)
        except ValueError as exc:
            # A single stdout line past the stream limit. Raised after the SSE
            # headers are already out, so an unhandled one ends the response
            # with zero frames and the gateway reports a turn that produced
            # nothing — total silence for the user.
            log.error("%s session %s: unreadable dsh output: %s", NAME, sid, exc)
            stderr = str(exc).encode()
        state["proc"] = None
        # Every turn, not only the abandoned ones. The launcher is a node
        # process that spawns tool and code-runtime children; the leader
        # exiting does not take them with it, and anything still running
        # reparents to PID 1 — which inside the mind's container is this
        # process. codex's adapter kills the group on every turn end for the
        # same reason.
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    finally:
        if reading is not None and not reading.done():
            # A turn abandoned mid-read - stalled, or its reader gone - leaves
            # this task holding the pipe with nobody to take its result.
            reading.cancel()
        for path in (task_path, objective_path):
            if path is None:
                continue
            try:
                os.unlink(path)
            except OSError:
                pass

    if timed_out:
        await _check_failed_turn(state, conversation_id, env, "TURN_TIMEOUT")
        yield {
            "type": "assistant",
            "message": {"role": "assistant",
                        "content": [{"type": "text", "text": stopped_because}]},
        }
        yield {"type": "result", "session_id": conversation_id,
               "stop_reason": "timeout", "is_error": True,
               "error_code": "TURN_TIMEOUT"}
        return

    report = _parse_report(lines)
    if report is None and state.get("killed"):
        # Stopped on purpose — a kill, or a release to another surface. The
        # crash sentence below would read as the harness falling over.
        await _check_failed_turn(state, conversation_id, env, "TURN_KILLED")
        yield {"type": "result", "session_id": conversation_id,
               "stop_reason": "stopped", "is_error": False}
        return
    if report is None:
        # A process that wrote no report did not complete a turn, whatever its
        # exit status says. Reporting it as an empty success would make a
        # crashed harness indistinguishable from a model with nothing to say.
        detail = stderr.decode(errors="replace").strip()[-2000:]
        log.error("%s session %s: dsh wrote no turn report (rc=%s) %s",
                  NAME, sid, returncode, detail)
        await _check_failed_turn(state, conversation_id, env, "NO_TURN_REPORT")
        yield {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{
                "type": "text",
                "text": "The harness exited without reporting a turn"
                        f" (exit {returncode})."
                        + (f"\n\n{detail}" if detail else ""),
            }]},
        }
        yield {"type": "result", "session_id": conversation_id,
               "stop_reason": "no-report", "is_error": True}
        return

    for frame in _turn_frames(sid, state, conversation_id, report):
        yield frame


#: The image types dsh's read_image opens, by the extension it reads them by.
_IMAGE_SUFFIXES = {"image/jpeg": ".jpg", "image/png": ".png",
                   "image/webp": ".webp", "image/gif": ".gif"}


def _save_attached_images(images: list[dict]) -> tuple[list[Path], list[str]]:
    """Write each attached image to a file the dsh process can open.

    Returns the saved paths and, for each image that could not be saved, the
    reason in words. A failure is per image: one unreadable attachment does not
    cost the others.
    """
    saved: list[Path] = []
    failures: list[str] = []
    directory = DSH_HOME / "attachments"
    for index, image in enumerate(images, start=1):
        if not isinstance(image, dict):
            failures.append(f"image {index} arrived in a shape this mind cannot read")
            continue
        media_type = str(image.get("media_type") or "image/jpeg").lower()
        suffix = _IMAGE_SUFFIXES.get(media_type)
        if suffix is None:
            failures.append(f"image {index} is {media_type}, which read_image cannot open")
            continue
        try:
            data = base64.b64decode(image.get("data") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            failures.append(f"image {index} arrived as unreadable data")
            continue
        if not data:
            failures.append(f"image {index} arrived empty")
            continue
        try:
            directory.mkdir(parents=True, exist_ok=True)
            handle, raw_path = tempfile.mkstemp(prefix="image-", suffix=suffix, dir=directory)
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
        except OSError as exc:
            failures.append(f"image {index} could not be written ({exc.strerror or exc})")
            continue
        saved.append(Path(raw_path))
    return saved, failures


async def _model_takes_images(model: str) -> bool | None:
    """Whether the inference proxy says this model reads pictures.

    True, False, or None when the proxy does not say or cannot be read. Only
    False withholds an image: almost no model declares the flag, and treating
    unknown as no would keep every attachment from minds that can see them.
    """
    try:
        rows = await models_api.build_catalog(RUNTIME_PATH, harness="dsh")
    except Exception:  # noqa: BLE001 — a listing that cannot be read says nothing
        return None
    for row in rows:
        if row.get("name") == model:
            flag = row.get("accepts_images")
            return flag if isinstance(flag, bool) else None
    return None


def _with_attachment_paths(content: str, paths: list[Path]) -> str:
    """The turn's text with every saved attachment named for read_image."""
    if not paths:
        return content
    lines = [f"[Attached image saved at {path} — open it with read_image to see it.]"
             for path in paths]
    return "\n\n".join([content, *lines]) if content else "\n\n".join(lines)


async def _run_dsh_turn(
    sid: str, content: str, images: list[dict] | None, goal_rounds: object = None,
) -> Any:
    """Answer one turn on this conversation, by whichever dispatch it needs."""
    state = SESSIONS.get(sid)
    if state is None:
        yield {"type": "result", "is_error": True}
        return
    # Cleared per turn: the flag is the *previous* turn's verdict, and a fresh
    # turn nobody has interrupted must not report itself as stopped on purpose
    # the moment its own output is unreadable.
    state["killed"] = False
    conversation_id = state["conversation_id"]

    if images:
        # dsh takes no inline image, but its read_image tool opens a file. Each
        # attachment is written where the dsh process can read it and the turn
        # names the path, so the model sees the picture rather than the
        # operator being told it never arrived.
        if await _model_takes_images(state["model"]) is False:
            saved, failures = [], [f"{state['model']} takes no image input, so"
                                   f" {'it was' if len(images) == 1 else 'they were'}"
                                   " not shown to it"]
            unsent = len(images)
        else:
            saved, failures = _save_attached_images(images)
            unsent = len(failures)
        content = _with_attachment_paths(content, saved)
        if failures:
            # Said out loud rather than logged: a model answering the text as
            # if nothing was attached looks like a model that ignored it.
            log.warning("%s session %s: attachment(s) not saved: %s", NAME, sid,
                        "; ".join(failures))
            yield {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{
                    "type": "text",
                    "text": f"({unsent} attached image(s) did not reach the"
                            " model: "
                            + "; ".join(failures) + ".)",
                }]},
            }

    try:
        env = await _compose_turn_env(sid, state)
    except RuntimeError as exc:
        # Said out loud, like the spawn failures. This raises on a mind whose
        # own configuration cannot size a model request, and an unhandled one
        # here ends the response with zero frames — the gateway reports a turn
        # that produced nothing, which is total silence for the operator who is
        # the only person able to fix it.
        log.error("%s session %s: %s", NAME, sid, exc)
        yield {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"Error: {exc}"}]},
        }
        yield {"type": "result", "session_id": conversation_id, "stop_reason": "error",
               "is_error": True, "error_code": "MIND_MISCONFIGURED", "error": str(exc)}
        return

    rounds = _goal_rounds(goal_rounds)
    if rounds > 1:
        await _stop_resident(state)
        async for event in _run_one_shot_turn(sid, state, content, env, rounds):
            yield event
        return
    async for event in _run_resident_turn(sid, state, content, env):
        yield event


async def send(sid: str, body: dict) -> Any:
    """Run one dsh turn for this session and stream it back."""
    content = body.get("content", "")
    images = body.get("images")
    if sid not in SESSIONS:
        return JSONResponse({"error": f"Session {sid} not found"}, status_code=404)

    # Turn-bleed guard. Two concurrent turns on one conversation would be two
    # dsh processes resuming one session store, which is how a transcript ends
    # up with two interleaved turns and neither one's history intact.
    sess = SESSIONS[sid]
    if sess.get("in_flight"):
        return JSONResponse({"error": "Turn in progress, retry shortly"}, status_code=409)
    sess["in_flight"] = True

    async def stream() -> Any:
        try:
            async for event in _run_dsh_turn(sid, content, images, body.get("goal_rounds")):
                yield f"data: {json.dumps(event)}\n\n"
        finally:
            # Every exit path: completion, client disconnect, exception. An
            # abandoned stream must not lock the conversation out of its next
            # turn, and must not leave a dsh process group running.
            sess["in_flight"] = False
            leftover = sess.get("proc")
            if leftover is not None:
                await _reap_proc(leftover)
                sess["proc"] = None

    return StreamingResponse(stream(), media_type="text/event-stream")


async def interrupt_session(sid: str) -> Any:
    """Stop the turn in flight and leave the conversation standing.

    A per-turn harness has no interrupt of its own: the only thing to stop is
    the process, and the conversation lives in dsh's session store on disk, so
    killing one turn costs the turn and nothing else. The session row, its
    resume id and every completed turn survive — which is what separates this
    from `DELETE`.

    It used to answer `ok` and do nothing, which is the shape that matters:
    the surface told the operator the work had been interrupted while forty
    goal rounds carried on behind it, and the only remedy left was bouncing
    the container. A refusal reported as a success is worse than a refusal.
    """
    sess = SESSIONS.get(sid)
    if sess is None:
        return JSONResponse({"error": f"Session {sid} not found"}, status_code=404)
    proc = sess.get("proc")
    resident = sess.get("resident")
    if proc is not None and proc.returncode is None:
        # A goal run, which owns its own process.
        # Read by the turn generator, which reports a process that wrote no
        # report as stopped on purpose rather than as a harness that fell over.
        sess["killed"] = True
        await _reap_proc(proc)
        sess["proc"] = None
    elif resident is not None and sess.get("in_flight"):
        # The resident process is the turn's only driver, so stopping the turn
        # costs the process. The conversation is in dsh's session store on
        # disk, so the next turn resumes it in a new one — which is what
        # separates this from `DELETE`.
        sess["killed"] = True
        await _stop_resident(sess)
    else:
        # A resident process with no turn in flight is not something running.
        # Killing it here would answer "interrupted" for a conversation that
        # was only sitting idle, and cost the residency a settled background
        # child needs.
        return {"ok": True, "session_id": sid, "message": "nothing_running"}
    log_event(log, "turn.interrupted", mind_id=MIND_ID, mind_name=NAME, session_id=sid)
    return {"ok": True, "session_id": sid, "message": "interrupted"}


async def release_session(sid: str, surface: str) -> Any:
    """Stop one live surface. dsh's session lives on disk, so nothing is lost.
    """
    if surface == "terminal":
        released = teardown_pty(sid)
        return {"session_id": sid, "surface": surface, "released": released}
    if surface != "stream":
        return JSONResponse({"error": "surface must be stream"}, status_code=400)
    sess = SESSIONS.pop(sid, None)
    if sess is not None:
        sess["killed"] = True
        await _stop_resident(sess)
        await _reap_proc(sess.get("proc"))
    return {"session_id": sid, "surface": surface, "released": sess is not None}


async def kill_session(sid: str) -> dict:
    sess = SESSIONS.pop(sid, None)
    if sess is not None:
        sess["killed"] = True
        await _stop_resident(sess)
        await _reap_proc(sess.get("proc"))
    teardown_pty(sid)
    PANE_CONVERSATION_ENV.pop(sid, None)
    log.info("Killed %s session %s", NAME, sid)
    log_event(log, "session.closed", mind_id=MIND_ID, mind_name=NAME, session_id=sid)
    return {"session_id": sid, "status": "closed"}

