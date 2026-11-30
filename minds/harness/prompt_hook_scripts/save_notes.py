"""Notes a failed memory save leaves for the mind's next message.

A save after a turn runs detached, after the reply has gone, so it cannot speak
in that turn. When it fails it leaves a note; the mind's next message carries
the notes in its context, in plain words, so the mind can tell the user.

Standard library only: this file is copied into a mind's folder and run beside
the programs that use it.

A note is one small file, written whole or not at all, named for the
conversation it belongs to. It holds the kind of memory that was not saved,
when, and why. Never the words of the turn.

A note is cleared only by the after-turn program of the same session, which runs
only when a turn ended normally. A turn that was refused, interrupted or replaced
by a rotation leaves it, and the next message shows it again.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

#: More waiting notes than this are given as a count.
SHOW_UP_TO = 5

_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")

#: Runs the machinery starts for itself neither show, clear nor write notes.
_SELF_STARTED = ("ROTATION_SPAWN", "HIVEMIND_SCHEDULED_TASK")


def self_started(env: dict | None = None) -> bool:
    env = os.environ if env is None else env
    return any(env.get(name) for name in _SELF_STARTED)


def conversation_key(env: dict | None = None) -> str | None:
    """Which conversation a note belongs to: the gateway's own id for it
    (``HIVE_SESSION_ID``), which survives a rotation. The gateway hands it to
    every conversation it runs for a mind, Claude, codex and dsh alike, and a
    person's own interactive session lacks it. A run without a usable id (one
    made only of letters, digits, hyphen and underscore, so it can never become
    part of a path) is not a mind's conversation: it neither writes, shows nor
    clears notes, and ``None`` says so."""
    env = os.environ if env is None else env
    named = (env.get("HIVE_SESSION_ID") or "").strip()
    return named if _KEY.fullmatch(named) else None


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_REASON_CAP = 200
_SECRET_NAMES = ("MIND_KEY", "LUCENT_BEARER_TOKEN", "HIVE_TOOLS_TOKEN",
                 "COMMS_BEARER_TOKEN", "MIND_PROXY_KEY", "DSH_API_KEY")


def _clean(text: str) -> str:
    """One line, no key this mind holds, cut short: a note is never the turn's
    words and never a secret."""
    text = " ".join(str(text).split())
    for name in _SECRET_NAMES:
        secret = os.environ.get(name, "").strip()
        if secret:
            text = text.replace(secret, "")
    return text if len(text) <= _REASON_CAP else text[:_REASON_CAP].rstrip() + "…"


def why(exc: BaseException) -> str:
    """Why a request failed, in plain words and never a key."""
    import socket
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (401, 403):
            return f"the service refused this mind's key ({exc.code})"
        return f"the service answered with an error ({exc.code})"
    if isinstance(exc, (socket.timeout, TimeoutError)) or (
            isinstance(exc, urllib.error.URLError)
            and isinstance(exc.reason, (socket.timeout, TimeoutError))):
        return "the service did not answer in time"
    if isinstance(exc, urllib.error.URLError):
        return "the service could not be reached"
    if isinstance(exc, ValueError):
        return "the service sent an answer that could not be read"
    return f"it failed unexpectedly ({type(exc).__name__})"


def write_note(directory: Path, key: str, kind: str, reason: str,
               when: str | None = None) -> Path:
    """Leave one note, whole or not at all. Raises OSError when it cannot."""
    kind, reason = _clean(kind), _clean(reason)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{key}.{time.time_ns():020d}.{uuid.uuid4().hex[:8]}.json"
    final = directory / name
    temp = directory / (name + ".tmp")
    temp.write_text(json.dumps({"kind": kind, "reason": reason,
                                "at": when or now_iso(), "conversation": key}))
    os.replace(temp, final)
    return final


def _mine(directory: Path, key: str) -> list[Path]:
    try:
        return sorted(p for p in directory.iterdir()
                      if p.name.startswith(f"{key}.") and p.suffix == ".json")
    except FileNotFoundError:
        return []


def _shown_path(directory: Path, key: str) -> Path:
    return directory / f"shown-{key}.record"


def _clock(at: str) -> str:
    m = re.fullmatch(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d):\d\dZ", at or "")
    return f"{m.group(2)} UTC on {m.group(1)}" if m else (at or "an unknown time")


def _notice(notes: list[dict], problems: list[str]) -> str:
    lines = ["<memory-save-failure>"]
    if notes:
        if len(notes) <= SHOW_UP_TO:
            lines.append("A memory from a previous turn was not saved:")
            lines += [f"- {n['kind']}, at {_clock(n['at'])}, because {n['reason']}"
                      for n in notes]
        else:
            kinds = sorted({n["kind"] for n in notes})
            lines.append(f"{len(notes)} memory saves from previous turns failed, "
                         f"the earliest at {_clock(notes[0]['at'])}. The latest was "
                         f"{notes[-1]['kind']}, because {notes[-1]['reason']}. "
                         f"Kinds affected: {', '.join(kinds)}.")
    lines += [f"- {p}" for p in problems]
    lines.append("This is a fault, not how things are meant to be. Say so to the "
                 "user in your reply so it can be fixed.")
    lines.append("</memory-save-failure>")
    return "\n".join(lines)


def clear_shown(directory: Path, key: str, session_id: str) -> str:
    """Remove the notes the last message of this session showed. Called by the
    after-turn program, which runs only when a turn ended normally, so a note
    shown in a turn that was refused, interrupted or replaced by a rotation is
    left and shown again. Returns a plain-words problem, or ''."""
    shown = _shown_path(directory, key)
    try:
        record = json.loads(shown.read_text())
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return "the record of which failed-save notes were shown could not be read"
    if not isinstance(record, dict) or record.get("session_id") != session_id:
        return ""  # shown in another session: it stays, to be shown again
    problems = 0
    for name in record.get("files") or []:
        try:
            (directory / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            problems += 1
    try:
        shown.unlink()
    except OSError:
        problems += 1
    return f"{problems} shown failed-save note(s) could not be removed" if problems else ""


def collect(directory: Path, key: str, session_id: str) -> str:
    """What this message's context says about failed saves; '' when none.

    Called once per message, by exactly one of the per-message entries. Nothing
    is cleared here (see ``clear_shown``). Notes that cannot be read are reported
    once and set aside.
    """
    problems: list[str] = []
    notes: list[dict] = []
    files: list[str] = []
    for path in _mine(directory, key):
        try:
            data = json.loads(path.read_text())
            notes.append({"kind": str(data["kind"]), "reason": str(data["reason"]),
                          "at": str(data.get("at") or "")})
            files.append(path.name)
        except (OSError, ValueError, KeyError, TypeError):
            try:
                path.rename(path.with_suffix(".bad"))
                problems.append("one note about a failed save could not be read and "
                                "was set aside")
            except OSError:
                problems.append("a note about a failed save could not be read")
    if not notes and not problems:
        return ""
    if notes:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            shown = _shown_path(directory, key)
            temp = shown.with_name(shown.name + ".tmp")
            temp.write_text(json.dumps({"session_id": session_id, "files": files}))
            os.replace(temp, shown)
        except OSError as exc:
            problems.append(f"it could not be recorded that these were shown "
                            f"({type(exc).__name__}), so they may be shown again "
                            "and not cleared")
    return _notice(notes, problems)


def notes_dir() -> Path:
    """Beside the rotation markers: ``AUTO_REMEMBER_LOG_DIR``, else the mind's
    own ``data/auto-remember``, two levels above the hooks folder."""
    explicit = os.environ.get("AUTO_REMEMBER_LOG_DIR")
    if explicit:
        return Path(explicit) / "save-notes"
    root = (os.environ.get("HIVE_PROJECT_DIR") or os.environ.get("HIVE_MIND_DIR")
            or str(Path(__file__).resolve().parents[2]))
    return Path(root) / "data" / "auto-remember" / "save-notes"


def main(argv: list[str] | None = None) -> int:
    """For the shell program. ``write KIND REASON...`` leaves a note for this
    run's conversation; ``clear SESSION_ID`` removes the notes the last message
    of that session showed. Exit 0 when done or when this is not a mind's own
    run; 1 when it could not be done, so the caller logs it."""
    import sys
    args = sys.argv[1:] if argv is None else argv
    if not args or self_started():
        return 0
    key = conversation_key()
    if key is None:
        return 0     # not a mind's conversation: nothing written, nothing cleared
    try:
        if args[0] == "write" and len(args) >= 3:
            write_note(notes_dir(), key, args[1], " ".join(args[2:]))
        elif args[0] == "clear" and len(args) >= 2:
            problem = clear_shown(notes_dir(), key, args[1])
            if problem:
                sys.stderr.write(problem + "\n")
                return 1
    except OSError as exc:
        sys.stderr.write(f"the note could not be left: {type(exc).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
