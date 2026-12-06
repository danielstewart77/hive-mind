"""The one tested copy of the per-message program for Claude and codex minds.

Every mind runs a small program on each message it receives, which fetches the
mind's behaviour rules, the memories most like the message, and what the hive
knows about the people the message names. The dsh copy lives beside its
siblings in ``dsh_hook_scripts``; this is the copy for Claude and codex minds,
which until now existed only as hand-kept files in each mind's folder.

``install`` puts the tracked copy where a mind runs it from, and ``drifted``
names every installed copy that no longer matches it, so a mind still running
an older copy can be seen. Neither starts, stops or restarts anything.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from minds.harness import hook_install

_HERE = Path(__file__).resolve().parent

#: Where the tracked copy is kept in this repository.
SCRIPT = _HERE / "prompt_hook_scripts" / "contextual_retrieval.py"

#: Every file a Claude or codex mind runs from its hooks folder for this:
#: the per-message program, the notes a failed save leaves for it to show, and
#: the after-turn save program that leaves them.
FILES = {
    "contextual_retrieval.py": SCRIPT,
    "save_notes.py": _HERE / "prompt_hook_scripts" / "save_notes.py",
    "auto_remember.sh": _HERE / "stop_hook_scripts" / "auto_remember.sh",
}

#: What a mind of the dsh kind runs from its own hooks folder when its hook file names
#: the shell after-turn saver: the saver, the notes a failed save leaves, and the
#: reader of the dsh turn log. Its per-message program is its own and is never
#: replaced by this installer (the dsh kind runs another one than Claude and codex).
SAVER_FILES = {
    "auto_remember.sh": FILES["auto_remember.sh"],
    "save_notes.py": FILES["save_notes.py"],
    "dsh_transcript.py": _HERE / "dsh_hook_scripts" / "dsh_transcript.py",
}

#: Where each kind of mind keeps its copy, under ``minds/<name>/``.
LOCATIONS = {"claude": ".claude/hooks", "codex": ".codex/hooks"}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def target(mind_dir: Path, kind: str) -> Path:
    if kind not in LOCATIONS:
        raise ValueError(f"no such kind of mind: {kind!r}; one of {sorted(LOCATIONS)}")
    return Path(mind_dir) / LOCATIONS[kind] / "contextual_retrieval.py"


def _place(source: Path, out: Path) -> None:
    """Copy one tracked file into place, keeping what it replaces: beside it under
    a dated name (``<name>.before-install-<date and time>``), and replacing the file
    in one step so a program running from it is never left reading half of two."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_file() and _digest(out) != _digest(source):
        hook_install.keep(out)
    hook_install.replace_whole(source, out)


def install(mind_dir: Path, kind: str) -> Path:
    """Write the tracked files into this mind's folder; the per-message
    program's path.

    Replaces the mind's existing copies. What each replaces is first kept
    beside it under a dated name (``<name>.before-install-<date and time>``),
    so nothing is lost.
    """
    out = target(mind_dir, kind)
    for name, source in FILES.items():
        _place(source, out.parent / name)
    return out


def install_folder(folder: Path) -> list[str]:
    """Write the tracked files into one hooks folder, wherever it is, and name
    the files that changed.

    For a mind whose hooks folder is not ``minds/<name>/.claude/hooks`` or
    ``.codex/hooks``: an edge mind keeps Claude's at the machine's own
    ``~/.claude/hooks`` and codex's at ``~/.codex/hooks``. What a file replaces is
    kept beside it exactly as ``install`` keeps it.
    """
    changed = []
    for name, source in FILES.items():
        out = Path(folder) / name
        if out.is_file() and _digest(out) == _digest(source):
            continue
        _place(source, out)
        changed.append(name)
    return changed


#: The one-line file beside the after-turn program that names the mind's own folder,
#: for a mind that is run by hand outside the service, or inside a container whose
#: image holds another folder of the same name. It is the mind's, not tracked: the
#: installer writes it only when told the folder, and the drift check does not
#: compare it.
MIND_ROOT_FILE = "mind-root"


def write_mind_root(folder: Path, mind_root: Path, as_seen_inside: bool = False,
                    check_only: bool = False) -> bool:
    """Name the mind's folder beside the after-turn program. True when it changed.

    What may be named: a whole path (never one relative to wherever the command
    ran), not the top of the machine, not a link, and, when it is on this
    machine, a folder that is there and holds a ``.env`` of a mind. A path as
    the mind's container sees it cannot be checked from here, and the after-turn
    program checks it at every save instead. The hooks folder itself may not be a
    link. Never name a folder for a hooks folder several minds share: this cannot
    tell, and the program refuses at the save a folder whose .env is another mind
    than the one the service started. Anything else is refused in words, and
    nothing is written. ``check_only`` does every check and writes nothing."""
    root = Path(mind_root)
    if not root.is_absolute():
        raise ValueError(f"{mind_root} is not a whole path (it must begin with /), so it was not written")
    if root == Path(root.anchor):
        raise ValueError("the top of the machine cannot be a mind's folder, so nothing was written")
    if Path(folder).is_symlink():
        raise ValueError(f"{folder} is a link, so nothing was written through it")
    if not as_seen_inside:
        if root.is_symlink():
            raise ValueError(f"{mind_root} is a link, so it was not written")
        if not root.is_dir():
            raise ValueError(f"{mind_root} is not a folder, so it was not written")
        if not (root / ".env").is_file():
            raise ValueError(f"{mind_root} holds no .env of a mind, so it was not written")
    out = Path(folder) / MIND_ROOT_FILE
    text = f"{mind_root}\n"
    if out.is_file() and not out.is_symlink() and out.read_text() == text:
        return False
    if not check_only:
        hook_install.write_text_whole(out, text)
    return True


def folder_drift(folder: Path) -> list[str]:
    """The tracked files this hooks folder lacks or holds a different copy of.
    The folder was named, so a file missing from it is as old as one that differs."""
    return [name for name, source in FILES.items()
            if not (Path(folder) / name).is_file()
            or _digest(Path(folder) / name) != _digest(source)]


def saver_folders(minds_dir: Path) -> list[tuple[str, Path]]:
    """Every folder, as ``(mind, folder)``, whose hook file (a dsh mind's ``hooks.json``)
    names a shell after-turn saver. The folder is the one that saver is named in.
    A hook file that cannot be read is skipped here and named by the dsh check."""
    from minds.harness import dsh_hooks
    import shlex
    out: list[tuple[str, Path]] = []
    for mind in sorted(p for p in Path(minds_dir).iterdir() if p.is_dir()):
        for config_path, _programs in dsh_hooks.hook_files(mind):
            try:
                config = json.loads(config_path.read_text())
            except (ValueError, OSError):
                continue
            for groups in (config.get("hooks") or {}).values():
                for group in groups if isinstance(groups, list) else []:
                    for hook in (group or {}).get("hooks") or [] if isinstance(group, dict) else []:
                        command = hook.get("command") if isinstance(hook, dict) else None
                        if not isinstance(command, str):
                            continue
                        try:
                            words = shlex.split(command)
                        except ValueError:
                            words = command.split()
                        for word in words:
                            if word.endswith("/auto_remember.sh") or word == "auto_remember.sh":
                                prefix = f"{dsh_hooks.CONTAINER_APP_ROOT}/minds/"
                                if word.startswith(prefix):
                                    where = Path(minds_dir) / word[len(prefix):]
                                else:
                                    where = Path(word)
                                found = (mind.name, where.parent)
                                if found not in out:
                                    out.append(found)
    return out


def saver_drift(folder: Path) -> list[str]:
    """The saver files this folder lacks or holds a different copy of."""
    return [name for name, source in SAVER_FILES.items()
            if not (Path(folder) / name).is_file()
            or _digest(Path(folder) / name) != _digest(source)]


def install_saver(folder: Path) -> list[str]:
    """Put the tracked saver, its notes module and the dsh log reader into one
    folder, touching nothing else there (the mind's own per-message program, hook
    file and every other file stay as they are). What each replaces is kept beside it.
    The names of the files that changed."""
    changed = []
    for name, source in SAVER_FILES.items():
        out = Path(folder) / name
        if out.is_file() and not out.is_symlink() and _digest(out) == _digest(source):
            continue
        _place(source, out)
        changed.append(name)
    return changed


def drifted(minds_dir: Path) -> list[str]:
    """Every mind whose installed copies are not the tracked ones, as
    ``<mind>/<kind>``. A mind with none of the files is not listed: it has
    nothing running that could be old. A mind with some of them but not all is:
    what is missing is as old as what differs."""
    wants = {name: _digest(src) for name, src in FILES.items()}
    found: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for kind in LOCATIONS:
            folder = target(mind, kind).parent
            present = {n: (folder / n) for n in FILES if (folder / n).is_file()}
            if not present:
                continue
            if len(present) != len(FILES) or any(
                    _digest(p) != wants[n] for n, p in present.items()):
                found.append(f"{mind.name}/{kind}")
    for name, folder in saver_folders(minds_dir):
        if saver_drift(folder):
            found.append(f"{name}/saver in {folder}")
    return found


#: What a Claude or codex mind's settings must carry for its own start-up check to offer
#: the harness: the after-turn save on Stop and the per-message program on every message.
#: The same two entries a mind's operator writes by hand, as ``(event, program, timeout)``.
REGISTERED = (
    ("Stop", "auto_remember.sh", None),
    ("UserPromptSubmit", "contextual_retrieval.py", 200),
)


def _hooks_of(path: Path, kind: str) -> dict:
    if not path.is_file():
        return {}
    if kind == "claude":
        return json.loads(path.read_text()).get("hooks") or {}
    import tomllib
    return tomllib.loads(path.read_text()).get("hooks") or {}


def _runs(hooks: dict, event: str, program: str) -> bool:
    return any(program.split(".")[0] in str((h or {}).get("command") or "")
               for g in hooks.get(event) or [] for h in (g or {}).get("hooks") or [])


def registered_problems(mind_dir: Path, kind: str) -> list[str]:
    """What a mind's settings still lack of ``REGISTERED``, in plain words; empty when
    both entries are there. Read as settings, not searched as text."""
    path = Path(mind_dir) / SETTINGS[kind]
    try:
        hooks = _hooks_of(path, kind)
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        return [f"{path} could not be read as settings ({type(exc).__name__})"]
    return [f"{path} does not run {program} on {event}"
            for event, program, _ in REGISTERED if not _runs(hooks, event, program)]


def register(mind_dir: Path, kind: str, *, container_minds_dir: str = "/usr/src/app/minds",
             python: str = "/opt/venv/bin/python3") -> list[str]:
    """Add to this mind's settings the entries of ``REGISTERED`` it does not run yet,
    and nothing else: every entry already there, run by hand or not, stays as it is, and
    one that runs the program already is not given a second. Names the entries added.
    Raises ``ValueError``, saying why, when the settings cannot be read or edited, and
    reads the file back before it says it is done."""
    mind_dir = Path(mind_dir)
    path = mind_dir / SETTINGS[kind]
    folder = f"{container_minds_dir.rstrip('/')}/{mind_dir.name}/{LOCATIONS[kind]}"
    try:
        hooks = _hooks_of(path, kind)
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        raise ValueError(f"{path} could not be read as settings ({type(exc).__name__}), "
                         "so nothing was registered") from exc
    wanted = []
    for event, program, timeout in REGISTERED:
        if _runs(hooks, event, program):
            continue
        command = (f"bash {folder}/{program}" if program.endswith(".sh")
                   else f"{python} {folder}/{program}")
        wanted.append((event, command, timeout))
    if wanted:
        if kind == "claude":
            data = json.loads(path.read_text()) if path.is_file() else {}
            block = data.setdefault("hooks", {})
            for event, command, timeout in wanted:
                block.setdefault(event, []).append({"matcher": "", "hooks": [
                    {"type": "command", "command": command,
                     **({"timeout": timeout} if timeout else {})}]})
            text = json.dumps(data, indent=2) + "\n"
        else:
            import tomllib
            old = path.read_text() if path.is_file() else ""
            features = tomllib.loads(old).get("features") or {}
            text = old + ("\n" if old and not old.endswith("\n") else "")
            if features.get("hooks") is not True:
                if "features" in tomllib.loads(old):
                    raise ValueError(f"{path} has a [features] table without hooks = true, "
                                     "which is not edited from here; nothing was registered")
                text += "[features]\nhooks = true\n\n"
            for event, command, timeout in wanted:
                text += (f"[[hooks.{event}]]\n\n[[hooks.{event}.hooks]]\ntype = \"command\"\n"
                         f"command = {json.dumps(command)}\n"
                         + (f"timeout = {timeout}\n" if timeout else "") + "\n")
            try:
                tomllib.loads(text)
            except Exception as exc:  # noqa: BLE001
                raise ValueError(f"the settings {path} would not be valid after the "
                                 f"registration ({exc}); nothing was written") from exc
        hook_install.write_text_whole(path, text)
    left = registered_problems(mind_dir, kind)
    if left:
        raise ValueError("; ".join(left))
    return [f"{event}: {Path(command.split()[-1]).name}" for event, command, _ in wanted]


def provision(mind_dir: Path, kind: str, *, container_minds_dir: str = "/usr/src/app/minds",
              python: str = "/opt/venv/bin/python3") -> dict:
    """Give a Claude or codex mind its memory programs: the tracked files in its hooks
    folder (``install``) and the two entries its settings must run (``register``). What the
    install replaces is kept beside it, as it is everywhere. Raises ``ValueError`` saying
    why when either step cannot be done, so a caller never reports a mind made that has
    not been given them."""
    try:
        program = install(Path(mind_dir), kind)
        added = register(Path(mind_dir), kind, container_minds_dir=container_minds_dir, python=python)
    except (OSError, hook_install.LinkRefused) as exc:
        raise ValueError(f"its {kind} memory programs could not be installed: {exc}") from exc
    left = folder_drift(program.parent)
    if left:
        raise ValueError(f"its {kind} memory programs are not the tracked copies after the "
                         f"install ({', '.join(left)})")
    return {"folder": str(program.parent), "registered": added}


#: How long the harness lets a mind's memory entry run. It must be at least the
#: program's own longest time (a long message is searched in pieces and is given a
#: few seconds for each); a lower setting stops the program before it has searched all
#: of a long message. Kept equal to the program's own limit, which a test compares.
MEMORY_TIMEOUT_SECONDS = 200

SETTINGS = {"claude": ".claude/settings.json", "codex": ".codex/config.toml"}


def _is_memory_command(command: object) -> bool:
    """The entry that sends memories and people: the program run with ``--memory``,
    or with no argument (the older shape that sends everything)."""
    return (isinstance(command, str) and "contextual_retrieval" in command
            and "--standing" not in command and "--session-start" not in command)


def _memory_timeouts(path: Path, kind: str) -> tuple[list[object], str]:
    """The timeout of each memory entry in a mind's settings (None when it sets
    none), and a plain-words problem when the file cannot be read or has no such entry."""
    try:
        if kind == "claude":
            hooks = json.loads(path.read_text()).get("hooks") or {}
        else:
            import tomllib
            hooks = tomllib.loads(path.read_text()).get("hooks") or {}
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        return [], f"its settings could not be read ({type(exc).__name__})"
    found = [(hook or {}).get("timeout")
             for group in hooks.get("UserPromptSubmit") or []
             for hook in (group or {}).get("hooks") or []
             if _is_memory_command((hook or {}).get("command"))]
    if not found:
        return [], "its settings have no memory entry to give the time to"
    return found, ""


def timeout_drift(minds_dir: Path) -> list[str]:
    """Every mind whose memory entry does not have the timeout the program needs,
    as ``<mind>/<kind>: <what is wrong>``. Read-only. A settings file that cannot be
    read, or has no memory entry, is listed with the reason."""
    out: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for kind, settings in SETTINGS.items():
            path = mind / settings
            if not path.is_file():
                continue
            found, problem = _memory_timeouts(path, kind)
            label = f"{mind.name}/{kind}"
            if problem:
                out.append(f"{label}: {problem}")
            elif any(t != MEMORY_TIMEOUT_SECONDS for t in found):
                shown = ", ".join("none set" if t is None else str(t) for t in found)
                out.append(f"{label}: memory entry timeout is {shown}; "
                           f"it must be {MEMORY_TIMEOUT_SECONDS}")
    return out


def path_drift(minds_dir: Path) -> list[str]:
    """Every Claude or codex mind with a hook entry whose file under the minds folder is
    not there, as ``<mind>/<kind>: <entry>``. Read-only."""
    from minds.harness.dsh_hooks import missing_hook_paths
    out: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for kind, settings in SETTINGS.items():
            path = mind / settings
            if not path.is_file():
                continue
            try:
                if kind == "claude":
                    hooks = json.loads(path.read_text()).get("hooks") or {}
                else:
                    import tomllib
                    hooks = tomllib.loads(path.read_text()).get("hooks") or {}
            except Exception as exc:  # noqa: BLE001 - reported, never swallowed
                out.append(f"{mind.name}/{kind}: its settings could not be read ({type(exc).__name__})")
                continue
            out += [f"{mind.name}/{kind}: a hook entry runs a file that is not there: {line}"
                    for line in missing_hook_paths({"hooks": hooks}, Path(minds_dir))]
    return out


def foreign_folder_notes(minds_dir: Path) -> list[str]:
    """Every Claude or codex mind whose settings file runs a file from the folder of a mind that
    is not itself, as ``<mind>/<kind>: ...``: a fault, said plainly, as it is for a dsh mind's
    hook file. After a rename the settings name the mind's own folder under its new name only."""
    from minds.harness.dsh_hooks import named_foreign_minds
    out: list[str] = []
    for mind in sorted(p for p in Path(minds_dir).iterdir() if p.is_dir()):
        for kind, settings in SETTINGS.items():
            path = mind / settings
            if not path.is_file():
                continue
            try:
                named = named_foreign_minds(path.read_text(), mind.name)
            except OSError as exc:
                out.append(f"{mind.name}/{kind}: its settings could not be read ({type(exc).__name__})")
                continue
            if named:
                out.append(f"{mind.name}/{kind}: its settings run programs from the folder of "
                           f"{', '.join(named)}, which is not this mind's own folder {mind.name}")
    return out


def set_memory_timeout(mind_dir: Path, kind: str) -> bool:
    """Give this mind's memory entry the timeout the program needs, in the settings
    file itself and nothing else in it. True when the file changed. Raises ``ValueError``,
    saying why, when it cannot: the file is unreadable or has no memory entry."""
    path = Path(mind_dir) / SETTINGS[kind]
    found, problem = _memory_timeouts(path, kind)
    if problem:
        raise ValueError(f"{path}: {problem}")
    if all(t == MEMORY_TIMEOUT_SECONDS for t in found):
        return False
    text = path.read_text()
    if kind == "claude":
        data = json.loads(text)
        for group in data["hooks"]["UserPromptSubmit"]:
            for hook in group.get("hooks") or []:
                if _is_memory_command(hook.get("command")):
                    hook["timeout"] = MEMORY_TIMEOUT_SECONDS
        new = json.dumps(data, indent=2) + ("\n" if text.endswith("\n") else "")
    else:
        import re
        lines = text.split("\n")
        i = 0
        while i < len(lines):
            if lines[i].startswith("command") and _is_memory_command(lines[i]):
                j = i + 1
                while j < len(lines) and lines[j].strip() and not lines[j].lstrip().startswith("["):
                    if re.match(r"\s*timeout\s*=", lines[j]):
                        lines[j] = f"timeout = {MEMORY_TIMEOUT_SECONDS}"
                        break
                    j += 1
                else:
                    lines.insert(i + 1, f"timeout = {MEMORY_TIMEOUT_SECONDS}")
            i += 1
        new = "\n".join(lines)
    hook_install.write_text_whole(path, new)
    again, problem = _memory_timeouts(path, kind)
    if problem or any(t != MEMORY_TIMEOUT_SECONDS for t in again):
        hook_install.write_text_whole(path, text, keep_old=False)
        raise ValueError(f"{path}: the timeout could not be set (the file was left as it was)")
    return True


def _commands(path: Path, kind: str) -> tuple[set[str], str]:
    """The ``SessionStart`` and ``UserPromptSubmit`` commands a mind's settings
    really declare, read as settings: Claude's ``hooks`` section in its JSON,
    codex's ``hooks`` tables in its TOML. Returns the two kinds of command and a
    plain-words problem when the file cannot be read as settings."""
    try:
        if kind == "claude":
            hooks = json.loads(path.read_text()).get("hooks") or {}
        else:
            import tomllib
            hooks = tomllib.loads(path.read_text()).get("hooks") or {}
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed
        return set(), f"its settings could not be read ({type(exc).__name__})"
    found: dict[str, set[str]] = {"SessionStart": set(), "UserPromptSubmit": set()}
    for event in found:
        for group in hooks.get(event) or []:
            for hook in (group or {}).get("hooks") or []:
                command = (hook or {}).get("command")
                if isinstance(command, str):
                    found[event].add(command)
    return found, ""  # type: ignore[return-value]


def missing_session_start(minds_dir: Path) -> list[str]:
    """Minds whose settings call the rules in pieces but carry no session-start
    entry, so a compacted conversation would lose its rules unseen. Read-only.
    The entry must be a real ``SessionStart`` hook running the program with
    ``--session-start``; a mention anywhere else does not count. A mind whose
    settings cannot be read is listed too, with the reason."""
    found: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for kind, settings in (("claude", ".claude/settings.json"),
                               ("codex", ".codex/config.toml")):
            path = mind / settings
            if not path.is_file():
                continue
            hooks, problem = _commands(path, kind)
            label = f"{mind.name}/{kind}"
            if problem:
                found.append(f"{label} ({problem})")
                continue
            pieces = any("contextual_retrieval" in c and "--standing" in c
                         for c in hooks["UserPromptSubmit"])
            started = any("contextual_retrieval" in c and "--session-start" in c
                          for c in hooks["SessionStart"])
            if pieces and not started:
                found.append(label)
    return found


def _session_start_warning(minds_dir: Path) -> str:
    bad = missing_session_start(minds_dir)
    if not bad:
        return ""
    return ("WARNING: these minds send their rules in pieces but have no "
            "session-start entry, so if their conversation is compacted the rules "
            "are lost and nobody is told: " + ", ".join(bad) +
            ". Add the session-start entry below to their settings.")


SETTINGS_NOTES = """\
Settings each Claude mind needs (the operator edits them; this command does not):
  UserPromptSubmit, one entry per piece of the rules, then the memory entry:
    bash <mind>/.claude/hooks/contextual_retrieval.sh --standing 0 2
    bash <mind>/.claude/hooks/contextual_retrieval.sh --standing 1 2
    bash <mind>/.claude/hooks/contextual_retrieval.sh --memory
      (its timeout, 200 seconds, is set by --install; see MEMORY_TIMEOUT_SECONDS)
  SessionStart, so rules lost when the conversation is compacted or cleared go
  out again on the next message (the program reads the event's source field;
  its exact shape is assumed from Claude Code's own program text and is not
  confirmed on this host):
    bash <mind>/.claude/hooks/contextual_retrieval.sh --session-start
Without these, a mind keeps the older behaviour: every rule on every message."""


def _folders(folders: list[Path], *, install: bool, check: bool,
             mind_root: Path | None = None, inside: bool = False) -> int:
    """Show or install the tracked files for named hooks folders. A dry run unless
    ``install``; with ``check`` the exit is 1 when any folder differs."""
    differs = 0
    for folder in folders:
        wrong = folder_drift(folder)
        if mind_root is not None and not check:
            would = write_mind_root(folder, mind_root, inside, check_only=not install)
            if would and install:
                print(f"{folder}: named {mind_root} as the mind's folder (file {MIND_ROOT_FILE})")
            elif would:
                print(f"{folder}: would name {mind_root} as the mind's folder (file {MIND_ROOT_FILE}); run again with --install")
        if not wrong:
            print(f"{folder}: already the tracked copies")
            continue
        differs += 1
        if install and not check:
            install_folder(folder)
            print(f"{folder}: installed {', '.join(wrong)} (any old copy kept as "
                  f"<name>.before-install-<date and time>)")
        else:
            print(f"{folder}: {', '.join(wrong)} differ or are missing"
                  + ("" if check else "; run again with --install"))
    return 1 if (check and differs) else 0


def main(argv: list[str] | None = None) -> int:
    """The command the operator runs. A dry run unless ``--install`` is given."""
    import argparse
    ap = argparse.ArgumentParser(
        prog="prompt_hooks",
        description="Show, or install, the tracked per-message program for "
                    "Claude and codex minds. Shows by default; changes nothing "
                    "unless --install is given. Installing REPLACES a mind's "
                    "existing copy; the replaced file is kept beside it as "
                    "contextual_retrieval.py.before-install-<date and time>. It never starts, "
                    "stops or restarts anything.")
    ap.add_argument("--minds-dir", type=Path,
                    help="the folder holding one folder per mind")
    ap.add_argument("--hooks-dir", type=Path, action="append", default=[],
                    help="one hooks folder to show or install into, for a mind whose "
                         "hooks are not under a minds folder (an edge mind's "
                         "~/.claude/hooks or ~/.codex/hooks); may be given more than once")
    ap.add_argument("--mind-root", type=Path,
                    help="with one --hooks-dir: the folder of the mind itself, written beside "
                         "the after-turn program for a mind run by hand outside the service "
                         "or inside a container (it is not put in a settings file)")
    ap.add_argument("--mind-root-inside-container", action="store_true",
                    help="the --mind-root path is the one the mind's container sees; it is "
                         "not looked for on this machine")
    ap.add_argument("--register", metavar="MIND",
                    help="with --minds-dir: give this one mind its memory programs and the two "
                         "settings entries that run them (what the hive site does for a mind it "
                         "makes); entries it already runs are left as they are")
    ap.add_argument("--install", action="store_true",
                    help="really replace the copies that differ")
    ap.add_argument("--check", action="store_true",
                    help="change nothing and exit 1 when any copy differs")
    args = ap.parse_args(argv)
    if not args.minds_dir and not args.hooks_dir:
        ap.error("give --minds-dir or at least one --hooks-dir")
    if args.register:
        if not args.minds_dir:
            ap.error("--register goes with --minds-dir")
        mind = args.minds_dir / args.register
        done = 0
        for kind, home in LOCATIONS.items():
            if not (mind / home.split("/")[0]).is_dir():
                continue
            try:
                result = provision(mind, kind)
            except ValueError as exc:
                print(f"ERROR: {args.register}/{kind}: {exc}")
                return 1
            done += 1
            print(f"{args.register}/{kind}: tracked programs in {result['folder']}; "
                  + (f"registered {', '.join(result['registered'])}" if result["registered"]
                     else "settings already run them"))
        if not done:
            print(f"ERROR: {args.register} has neither a .claude nor a .codex folder under {args.minds_dir}")
            return 1
        return 0
    if args.mind_root and args.minds_dir:
        ap.error("--mind-root names one mind's folder and goes with one --hooks-dir, not with --minds-dir")
    if args.mind_root_inside_container and not args.mind_root:
        ap.error("--mind-root-inside-container goes with --mind-root")
    if args.hooks_dir and not args.minds_dir:
        if args.mind_root and len(args.hooks_dir) != 1:
            ap.error("--mind-root names one mind's folder, so give one --hooks-dir with it")
        try:
            return _folders(args.hooks_dir, install=args.install, check=args.check,
                            mind_root=args.mind_root,
                            inside=args.mind_root_inside_container)
        except (ValueError, hook_install.LinkRefused) as exc:
            print(f"ERROR: {exc}")
            return 1
    changed = 0
    for mind in sorted(p for p in args.minds_dir.iterdir() if p.is_dir()):
        for kind in LOCATIONS:
            if not (mind / LOCATIONS[kind].split("/")[0]).is_dir():
                continue
            copy = target(mind, kind)
            folder = copy.parent
            if all((folder / n).is_file() and _digest(folder / n) == _digest(src)
                   for n, src in FILES.items()):
                print(f"{mind.name} {kind}: already the tracked copy")
                continue
            changed += 1
            if args.install and not args.check:
                install(mind, kind)
                print(f"{mind.name} {kind}: installed (any old copy kept as "
                      f"<name>.before-install-<date and time>)")
            else:
                state = ("would replace its copies" if copy.is_file()
                         else "would add the copies")
                print(f"{mind.name} {kind}: {state}")
    for name, folder in saver_folders(args.minds_dir):
        wrong = saver_drift(folder)
        label = f"{name} saver in {folder}"
        if not wrong:
            print(f"{label}: already the tracked copy")
            continue
        changed += 1
        if args.install and not args.check:
            try:
                install_saver(folder)
                print(f"{label}: installed {', '.join(wrong)} (any old copy kept as "
                      f"<name>.before-install-<date and time>); its own per-message "
                      "program and hook file were not touched")
            except (hook_install.LinkRefused, OSError) as exc:
                print(f"ERROR: {label}: {exc}")
                return 1
        else:
            print(f"{label}: would replace or add {', '.join(wrong)}")
    failed: list[str] = []
    for mind in sorted(p for p in args.minds_dir.iterdir() if p.is_dir()):
        for kind, settings in SETTINGS.items():
            if not (mind / settings).is_file():
                continue
            if args.install and not args.check:
                try:
                    if set_memory_timeout(mind, kind):
                        print(f"{mind.name} {kind}: memory entry timeout set to "
                              f"{MEMORY_TIMEOUT_SECONDS}")
                except (ValueError, OSError) as exc:
                    failed.append(f"{mind.name} {kind}: {exc}")
    if not args.install:
        for line in timeout_drift(args.minds_dir):
            print(f"WARNING: {line}")
    broken = path_drift(args.minds_dir) + foreign_folder_notes(args.minds_dir)
    for line in broken:
        print(f"ERROR: {line}")
    warning = _session_start_warning(args.minds_dir)
    if warning:
        print(warning)
    if args.check:
        return 1 if (changed or broken) else 0
    if not args.install:
        print(SETTINGS_NOTES)
        print(f"Dry run: nothing changed. {changed} to do. Installing replaces "
              "each existing copy (a backup is kept). Run again with --install.")
    if args.install:
        print(SETTINGS_NOTES)
    for line in failed:
        print(f"ERROR: the memory timeout was NOT set for {line}")
    return 1 if (failed or broken) else 0


if __name__ == "__main__":
    raise SystemExit(main())
