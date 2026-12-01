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

#: Where each kind of mind keeps its copy, under ``minds/<name>/``.
LOCATIONS = {"claude": ".claude/hooks", "codex": ".codex/hooks"}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def target(mind_dir: Path, kind: str) -> Path:
    if kind not in LOCATIONS:
        raise ValueError(f"no such kind of mind: {kind!r}; one of {sorted(LOCATIONS)}")
    return Path(mind_dir) / LOCATIONS[kind] / "contextual_retrieval.py"


def _place(source: Path, out: Path) -> None:
    """Copy one tracked file into place, keeping what it replaces: beside it as
    ``<name>.before-install``, numbered if one is already there."""
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.is_file() and _digest(out) != _digest(source):
        backup = out.with_name(out.name + ".before-install")
        n = 0
        while backup.exists():  # an earlier backup is never overwritten
            n += 1
            backup = out.with_name(f"{out.name}.before-install.{n}")
        shutil.copyfile(out, backup)
    shutil.copyfile(source, out)
    out.chmod(0o755)


def install(mind_dir: Path, kind: str) -> Path:
    """Write the tracked files into this mind's folder; the per-message
    program's path.

    Replaces the mind's existing copies. What each replaces is first kept
    beside it as ``<name>.before-install`` (numbered if one is already there),
    so nothing is lost.
    """
    out = target(mind_dir, kind)
    for name, source in FILES.items():
        _place(source, out.parent / name)
    return out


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
    return found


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
    path.write_text(new)
    again, problem = _memory_timeouts(path, kind)
    if problem or any(t != MEMORY_TIMEOUT_SECONDS for t in again):
        path.write_text(text)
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


def _snake(event: str) -> str:
    import re
    return re.sub(r"(?<!^)(?=[A-Z])", "_", event).lower()


def codex_untrusted(minds_dir: Path) -> list[str]:
    """Codex hook entries with no trust record, as ``<mind>: <event> <group>.<n>``.

    Codex keeps, in ``config.toml`` under ``hooks.state``, a ``trusted_hash`` for
    each hook entry, keyed ``<config path>:<event>:<group>:<index>``. An entry
    with no record, such as one just added, may be skipped by codex without a
    word. This reads the file as TOML and names every entry that has no record.
    It cannot say whether a record's hash still matches an edited entry: the hash
    is codex's own and is not computed here. A settings file that cannot be read
    is named too. Read-only."""
    import tomllib
    found: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        path = mind / ".codex" / "config.toml"
        if not path.is_file():
            continue
        try:
            data = tomllib.loads(path.read_text())
        except Exception as exc:  # noqa: BLE001 - named, not swallowed
            found.append(f"{mind.name}: settings could not be read ({type(exc).__name__})")
            continue
        hooks = data.get("hooks") or {}
        state = hooks.get("state") or {}
        recorded = set()
        for key in state:
            parts = str(key).rsplit(":", 3)
            if len(parts) == 4 and parts[0].endswith("config.toml"):
                recorded.add((parts[1], parts[2], parts[3]))
        for event, groups in hooks.items():
            if event == "state" or not isinstance(groups, list):
                continue
            for g, group in enumerate(groups):
                for n, _ in enumerate((group or {}).get("hooks") or []):
                    if (_snake(event), str(g), str(n)) not in recorded:
                        found.append(f"{mind.name}: {event} {g}.{n}")
    return found


def _codex_warning(minds_dir: Path) -> str:
    bad = codex_untrusted(minds_dir)
    if not bad:
        return ""
    return ("WARNING: these codex hook entries have no trust record, so codex may "
            "skip them without saying so: " + "; ".join(bad) +
            ". After editing a codex mind's hook entries, start that mind once and "
            "approve them in codex, then run this again.")


CODEX_NOTES = """\
Settings each codex mind needs (in <mind>/.codex/config.toml, with hooks = true
under [features]; the same three pieces and the session-start entry as Claude,
written as tables):
  [[hooks.UserPromptSubmit.hooks]]  command = "bash <mind>/.codex/hooks/contextual_retrieval.sh --standing 0 2"
  ... --standing 1 2, then --memory
  [[hooks.SessionStart.hooks]]      command = "bash <mind>/.codex/hooks/contextual_retrieval.sh --session-start"
Codex keeps a trust record (trusted_hash) for each hook entry under hooks.state.
Replacing a program file does not change an entry; editing or adding an entry
does, and the entry may then be skipped silently until codex trusts it again.
This command lists entries that have no record; it cannot recompute the hashes."""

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


def main(argv: list[str] | None = None) -> int:
    """The command the operator runs. A dry run unless ``--install`` is given."""
    import argparse
    ap = argparse.ArgumentParser(
        prog="prompt_hooks",
        description="Show, or install, the tracked per-message program for "
                    "Claude and codex minds. Shows by default; changes nothing "
                    "unless --install is given. Installing REPLACES a mind's "
                    "existing copy; the replaced file is kept beside it as "
                    "contextual_retrieval.py.before-install. It never starts, "
                    "stops or restarts anything.")
    ap.add_argument("--minds-dir", type=Path, required=True,
                    help="the folder holding one folder per mind")
    ap.add_argument("--install", action="store_true",
                    help="really replace the copies that differ")
    args = ap.parse_args(argv)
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
            if args.install:
                install(mind, kind)
                print(f"{mind.name} {kind}: installed (any old copy kept as "
                      f"<name>.before-install)")
            else:
                state = ("would replace its copies" if copy.is_file()
                         else "would add the copies")
                print(f"{mind.name} {kind}: {state}")
    failed: list[str] = []
    for mind in sorted(p for p in args.minds_dir.iterdir() if p.is_dir()):
        for kind, settings in SETTINGS.items():
            if not (mind / settings).is_file():
                continue
            if args.install:
                try:
                    if set_memory_timeout(mind, kind):
                        print(f"{mind.name} {kind}: memory entry timeout set to "
                              f"{MEMORY_TIMEOUT_SECONDS}")
                except (ValueError, OSError) as exc:
                    failed.append(f"{mind.name} {kind}: {exc}")
    if not args.install:
        for line in timeout_drift(args.minds_dir):
            print(f"WARNING: {line}")
    broken = path_drift(args.minds_dir)
    for line in broken:
        print(f"ERROR: {line}")
    warning = _session_start_warning(args.minds_dir)
    if warning:
        print(warning)
    codex_warning = _codex_warning(args.minds_dir)
    if codex_warning:
        print(codex_warning)
    print(CODEX_NOTES)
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
