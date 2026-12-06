"""Write a dsh mind's hooks: ``<minds>/<mind>/.dsh/hooks/`` and ``hooks.json``.

A dsh conversation is offered only when the mind's hook file carries the
hooks ``minds.mind_server`` requires — ``auto_remember`` and
``rotation_check`` on Stop, and a UserPromptSubmit hook — because a
conversation without them is one whose memory stops being written and which
grows until it overflows. This writes that set, from the scripts in
``minds/harness/dsh_hook_scripts/``:

* Stop: ``auto_remember.py`` (memory capture to lucent, classified through
  the inference proxy's chat route with the mind's key and
  ``HIVE_CLASSIFIER_MODEL``) and ``rotation_check.py`` (size report and rotation arm to
  comms).
* UserPromptSubmit: ``contextual_retrieval.py`` (standing rules, relevant
  memory and known persons from lucent) and ``rotation_fire.py`` (a terminal
  pane's staged rotation, fired on a typed prompt).

The scripts reach every service through the mind's own environment and
resolve every path from where they sit, so the copies are the same for every
mind. They are standard library only and run under the container's
``python3``. The hook file names them by their path inside the container,
because the adapter that runs the rotation check after a failed turn execs
the command without a shell.

The scripts are rewritten on every run, so a fix shipped in this repository
reaches a mind when the installer runs again. ``hooks.json`` is written only
when the mind has none: a hook added to it by hand is the operator's.

Standard library only::

    python3 -m minds.harness.dsh_hooks --mind NAME --out MINDS_DIR \\
        [--container-minds-dir /usr/src/app/minds]

It prints one JSON object naming what it wrote.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import sys
from pathlib import Path

from minds.harness import hook_install
from minds.harness.dsh_profile import profile_dir
from minds.harness.hook_commands import managed_python_command

#: Where the scripts are kept in this repository.
SCRIPTS_DIR = Path(__file__).resolve().parent / "dsh_hook_scripts"

#: Every file a mind's hooks directory receives.
SCRIPTS = (
    "hive_mind_env.py",
    "dsh_transcript.py",
    "auto_remember.py",
    "rotation_check.py",
    "rotation_fire.py",
    "contextual_retrieval.py",
    "save_notes.py",
)

#: Where a mind container sees the minds folder.
DEFAULT_CONTAINER_MINDS_DIR = "/usr/src/app/minds"

#: How long the harness lets the per-message memory entry run: at least the program's
#: own longest time (a long message is searched in pieces, a few seconds each). The
#: same figure the Claude and codex install step sets (prompt_hooks), compared by a test.
MEMORY_TIMEOUT_SECONDS = 200

#: Per event, the hook groups in order: ``(script, timeout seconds or None)``.
#: A UserPromptSubmit hook holds the prompt, so each has a bound.
EVENTS = {
    "Stop": [[("auto_remember.py", None), ("rotation_check.py", None)]],
    "UserPromptSubmit": [[("contextual_retrieval.py", MEMORY_TIMEOUT_SECONDS)], [("rotation_fire.py", 15)]],
}


def hooks_config(hooks_dir_in_container: str, *, python: str = "/opt/venv/bin/python") -> dict:
    """The hook file for scripts found at this path inside the container."""
    config: dict = {"hooks": {}}
    for event, groups in EVENTS.items():
        config["hooks"][event] = [
            {"hooks": [
                {"type": "command",
                 "command": f"{shlex.quote(python if script == 'rotation_check.py' else 'python3')} "
                            f"{shlex.quote(hooks_dir_in_container + '/' + script)}",
                 **({"timeout": timeout} if timeout else {})}
                for script, timeout in group
            ]}
            for group in groups
        ]
    return config


def _managed_rotation(command: object, managed_scripts: set[str]) -> bool:
    return any(
        managed_python_command(command, script_path=script) is not None
        for script in managed_scripts
    )


def _merge_rotation_hooks(existing: dict, generated: dict,
                          managed_scripts: set[str]) -> dict:
    """Refresh the two managed rotation entries without replacing user hooks."""
    result = dict(existing)
    hooks = dict(existing.get("hooks") or {})
    generated_hooks = generated.get("hooks") or {}
    for event in ("Stop", "UserPromptSubmit"):
        groups = hooks.get(event)
        if not isinstance(groups, list):
            groups = []
        kept = []
        for group in groups:
            if not isinstance(group, dict):
                kept.append(group)
                continue
            commands = group.get("hooks")
            if not isinstance(commands, list):
                kept.append(group)
                continue
            retained = [hook for hook in commands if not (
                isinstance(hook, dict)
                and _managed_rotation(hook.get("command"), managed_scripts)
            )]
            if retained:
                kept.append({**group, "hooks": retained})
        wanted = []
        for group in generated_hooks.get(event, []):
            selected = [hook for hook in group.get("hooks", [])
                        if _managed_rotation(hook.get("command"), managed_scripts)]
            if selected:
                wanted.append({**group, "hooks": selected})
        hooks[event] = kept + wanted
    result["hooks"] = hooks
    return result


def _is_memory_entry(command: object) -> bool:
    """The entry that sends memories and people: the per-message program, whether
    called directly or through its older shell wrapper, but not the rules pieces."""
    return (isinstance(command, str) and "contextual_retrieval" in command
            and "--standing" not in command and "--session-start" not in command)


def memory_timeouts(config: dict) -> list[object]:
    """The timeout of each memory entry in a hook file's contents (None when it sets none)."""
    return [hook.get("timeout")
            for group in (config.get("hooks") or {}).get("UserPromptSubmit") or []
            if isinstance(group, dict)
            for hook in group.get("hooks") or []
            if isinstance(hook, dict) and _is_memory_entry(hook.get("command"))]


def _with_memory_timeout(config: dict) -> dict:
    """The hook file's contents with every memory entry's timeout set and nothing
    else changed."""
    out = json.loads(json.dumps(config))
    for group in out["hooks"]["UserPromptSubmit"]:
        for hook in group.get("hooks") or []:
            if _is_memory_entry(hook.get("command")):
                hook["timeout"] = MEMORY_TIMEOUT_SECONDS
    return out


def hook_files(mind: Path) -> list[tuple[Path, Path]]:
    """Where a dsh mind keeps its hook file, as ``(hook file, its programs folder)``.

    Ordinarily ``.dsh/hooks.json`` with the programs in ``.dsh/hooks``. A mind whose
    compose file names a hook file of its own (``DSH_HOOKS_CONFIG``) keeps it as
    ``<mind>/hooks/hooks.json`` with the programs beside it, which the checks
    below used to miss: that mind was covered by none of them. Both places are
    read, and only those that hold a hook file are listed.
    """
    return [(config, programs) for config, programs in
            ((mind / ".dsh" / "hooks.json", mind / ".dsh" / "hooks"),
             (mind / "hooks" / "hooks.json", mind / "hooks"))
            if config.is_file()]


def timeout_drift(minds_dir: Path) -> list[str]:
    """Every dsh mind whose hook file gives its memory entry a different timeout, as
    ``<mind>: <what is wrong>``. Read-only; an unreadable file or one with no memory
    entry is listed with the reason."""
    out: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for path, _ in hook_files(mind):
            try:
                found = memory_timeouts(json.loads(path.read_text()))
            except (ValueError, OSError) as exc:
                out.append(f"{mind.name}: its hook file could not be read ({type(exc).__name__})")
                continue
            if not found:
                out.append(f"{mind.name}: its hook file has no memory entry to give the time to")
            elif any(t != MEMORY_TIMEOUT_SECONDS for t in found):
                shown = ", ".join("none set" if t is None else str(t) for t in found)
                out.append(f"{mind.name}: memory entry timeout is {shown}; "
                           f"it must be {MEMORY_TIMEOUT_SECONDS}")
    return out


#: Where a mind's container sees the repository; the same place on the host is the
#: folder above the minds folder.
CONTAINER_APP_ROOT = "/usr/src/app"

def _under_its_own_folder(word: str, minds_dir: Path) -> Path | None:
    """The place on this machine for a path inside the container under the minds folder.
    A path under another mind's folder is read as it says: it is judged, not excused."""
    prefix = f"{CONTAINER_APP_ROOT}/minds/"
    if not word.startswith(prefix):
        return None
    return Path(minds_dir) / word[len(prefix):]


def named_foreign_minds(text: str, mind: str) -> list[str]:
    """The minds whose folder a file's text runs something from, other than `mind` itself. The
    shared harness folder is not a mind's."""
    prefix = f"{CONTAINER_APP_ROOT}/minds/"
    return sorted({m for m in re.findall(re.escape(prefix) + r"([A-Za-z0-9_-]+)(?=[/\"'\s]|$)", text)
                   if m != mind and m != "harness"})


def foreign_folder_notes(minds_dir: Path) -> list[str]:
    """Every dsh mind whose hook file runs a file from the folder of a mind that is not
    itself, as ``<mind>: ...``. A fault, said plainly: after a rename the hook file names
    the mind's own folder under its new name and no other."""
    out: list[str] = []
    for mind in sorted(p for p in Path(minds_dir).iterdir() if p.is_dir()):
        for config_path, _ in hook_files(mind):
            try:
                text = config_path.read_text()
            except OSError:
                continue
            named = named_foreign_minds(text, mind.name)
            if named:
                out.append(f"{mind.name}: its hook file runs programs from the folder of {', '.join(named)}, "
                           f"which is not this mind's own folder {mind.name}")
    return out


def missing_hook_paths(config: dict, minds_dir: Path) -> list[str]:
    """Every hook entry in these hook-file contents that runs a file under the minds
    folder which is not there, as ``<event>: <command> -> <path>``. Only paths inside
    the minds folder are judged: that is where a misspelt mind name or a file never
    installed shows up. Read-only."""
    import shlex
    root = Path(minds_dir)
    found: list[str] = []
    for event, groups in (config.get("hooks") or {}).items():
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
                    host = _under_its_own_folder(word, root)
                    if host is not None and not host.exists():
                        found.append(f"{event}: {command.strip()[:120]} -> {word}")
    return found


def path_drift(minds_dir: Path) -> list[str]:
    """Every dsh mind with a hook entry whose file is not there, as
    ``<mind>: <entry>``, one line per entry."""
    out: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for path, _ in hook_files(mind):
            try:
                config = json.loads(path.read_text())
            except (ValueError, OSError) as exc:
                out.append(f"{mind.name}: its hook file could not be read ({type(exc).__name__})")
                continue
            out += [f"{mind.name}: a hook entry runs a file that is not there: {line}"
                    for line in missing_hook_paths(config, minds_dir)]
    return out


#: The files the per-message memory program runs from, in a mind's hooks folder.
MEMORY_PROGRAM_FILES = ("contextual_retrieval.py", "hive_mind_env.py", "save_notes.py")


def _digest(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


def program_drift(minds_dir: Path) -> list[str]:
    """Every dsh mind whose memory program is not the tracked one, as
    ``<mind>: <what is wrong>``. A mind running an older hand-kept copy (reached through
    its own shell wrapper) is the case this exists for."""
    out: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for config, hooks in hook_files(mind):
            wrong = [n for n in MEMORY_PROGRAM_FILES
                     if not (hooks / n).is_file() or _digest(hooks / n) != _digest(SCRIPTS_DIR / n)]
            if wrong:
                where = "" if hooks.parent.name == ".dsh" else f", in {hooks.relative_to(mind)}"
                out.append(f"{mind.name}: its memory program is not the tracked copy "
                           f"({', '.join(wrong)} differ or are missing{where})")
    return out


#: Every tracked program a hook file may run from a folder, other than the memory
#: ones above, and the folder-support files a mind's programs import. These are the
#: files the dsh check missed: the log reader, the dsh saver and the two rotation programs.
OTHER_PROGRAM_FILES = ("dsh_transcript.py", "auto_remember.py", "rotation_check.py", "rotation_fire.py")

#: Files that are compared in every hooks folder that holds them: the reader is imported by
#: the savers and the size check whichever of them the folder runs.
SUPPORT_FILES = ("dsh_transcript.py",)

#: Folders that keep a different rotation check on purpose, as ``(mind's permanent id, folder
#: below the mind's own, file)`` with why. The check names them as held, so they are neither
#: called out of date nor passed over in silence. Held by the id in the mind's runtime.yaml,
#: which a rename keeps, so a renamed mind is still held. A folder is added here only by a
#: reviewed change.
_EDGE_ROTATION = ("the edge repository's rotation check, which carries the rotation memory, "
                  "the summary and the model name that the tracked one does not")
HELD_ON_PURPOSE = {
    **{(mind_id, ".dsh/hooks", f): _EDGE_ROTATION
       for mind_id in ("565e5a66-d20c-4266-872a-3268c4c894fc",   # ada
                       "37cd48f9-1ed5-4875-91c1-a3b0464deafc",   # bilby
                       "b9f2dc0c-e0c5-466f-b6ab-30ed9bf60fae",   # bob
                       "128c1768-b659-4c83-86df-706690e344f4")   # nagatha
       for f in ("rotation_check.py", "rotation_fire.py")},
    **{("41984804-3ac1-4442-8f1b-606d8dd61d95", "hooks", f):     # cypher
       "its own rotation check, which the tracked one does not replace"
       for f in ("rotation_check.py", "rotation_fire.py")},
}


def _mind_id(mind_dir: Path) -> str | None:
    """The permanent id in a mind's runtime.yaml (a rename keeps it), or None."""
    try:
        for line in (Path(mind_dir) / "runtime.yaml").read_text().splitlines():
            if line.startswith("mind_id:"):
                return line.split(":", 1)[1].strip().strip("'\"") or None
    except OSError:
        return None
    return None


def _host_path(word: str, minds_dir: Path) -> Path | None:
    inside = _under_its_own_folder(word, minds_dir)
    if inside is not None:
        return inside
    if word.startswith("/"):
        return Path(word)
    return None


def program_folders(minds_dir: Path) -> list[tuple[str, Path, set[str]]]:
    """Every folder a dsh mind's hook file runs programs from, as ``(mind, folder, names)``
    where ``names`` are the tracked programs it runs there (by file or through a shell
    wrapper of the same name). The folder is where the entry says it is, which is not
    always the mind's ``.dsh/hooks``: Stash's hook file sits in ``hooks`` and runs her
    rotation check from ``.dsh/hooks``. A mind's role-hooks folder is added when it holds a
    reader."""
    stems = {Path(n).stem: n for n in SCRIPTS}
    found: dict[tuple[str, Path], set[str]] = {}
    for mind in sorted(p for p in Path(minds_dir).iterdir() if p.is_dir()):
        for config_path, programs in hook_files(mind):
            found.setdefault((mind.name, programs), set())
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
                            path = _host_path(word, minds_dir)
                            if path is not None and path.stem in stems:
                                found.setdefault((mind.name, path.parent), set()).add(stems[path.stem])
        role = mind / ".dsh" / "role-hooks"
        if (role / "dsh_transcript.py").is_file():
            found.setdefault((mind.name, role), set())
    return [(m, f, names) for (m, f), names in sorted(found.items(), key=lambda kv: (kv[0][0], str(kv[0][1])))]


def _held_reason(mind: str, folder: Path, name: str, minds_dir: Path) -> str | None:
    try:
        below = folder.relative_to(Path(minds_dir) / mind).as_posix()
    except ValueError:
        return None
    mind_id = _mind_id(Path(minds_dir) / mind)
    return HELD_ON_PURPOSE.get((mind_id, below, name)) if mind_id else None


def program_report(minds_dir: Path) -> tuple[list[str], list[str]]:
    """What the check says about the log reader, the dsh saver and the two rotation programs:
    ``(out of date, held on purpose)``, each line naming the mind, the file and the folder.
    A file is compared when the folder's hook file runs it, and the reader whenever the folder
    holds it. A file the hook file runs that is missing is out of date. A held file is named,
    never called out of date, and a held file that is missing is still out of date."""
    wrong: list[str] = []
    held: list[str] = []
    for mind, folder, named in program_folders(minds_dir):
        for name in OTHER_PROGRAM_FILES:
            here = folder / name
            if name not in named and not (name in SUPPORT_FILES and here.is_file()):
                continue
            if not folder.is_dir():
                continue  # path_drift names a hook entry whose folder is not there
            # A shell wrapper may stand for the program (auto_remember.sh, rotation_check.sh):
            # only a program named by its own file is required to be here.
            if not here.is_file():
                if (folder / (Path(name).stem + ".sh")).is_file() and name != "dsh_transcript.py" \
                        and _held_reason(mind, folder, name, minds_dir) is None \
                        and name in ("auto_remember.py",):
                    continue
                wrong.append(f"{mind}: {name} is missing from {folder}")
                continue
            if _digest(here) == _digest(SCRIPTS_DIR / name):
                continue
            why = _held_reason(mind, folder, name, minds_dir)
            if why:
                held.append(f"{mind}: {name} in {folder} is held on purpose ({why}); not compared")
            else:
                wrong.append(f"{mind}: {name} in {folder} is not the tracked copy")
    return wrong, held


def install_programs(mind: str, minds_dir: Path) -> dict:
    """Bring this mind's log reader, dsh saver and rotation programs up to date, in every folder
    its hook file runs them from, and nothing else. A file held on purpose is left as it is and
    named; a hook file, a shell wrapper and the memory program are never touched. What a file
    replaces is kept beside it as ``<name>.before-install-<date and time>``. Raises
    ``ValueError`` saying why when the mind has no hook file."""
    mine = [(f, names) for m, f, names in program_folders(minds_dir) if m == mind]
    if not mine:
        raise ValueError(f"{mind} has no hook file under {minds_dir}")
    replaced: list[str] = []
    kept: list[str] = []
    for folder, named in mine:
        for name in OTHER_PROGRAM_FILES:
            here = folder / name
            if name not in named and not (name in SUPPORT_FILES and here.is_file()):
                continue
            if here.is_file() and _digest(here) == _digest(SCRIPTS_DIR / name):
                continue
            if _held_reason(mind, folder, name, minds_dir):
                kept.append(f"{name} in {folder}")
                continue
            if not here.is_file() and name == "auto_remember.py" and (folder / "auto_remember.sh").is_file():
                continue
            if here.is_file():
                hook_install.keep(here)
            hook_install.replace_whole(SCRIPTS_DIR / name, here)
            replaced.append(f"{name} in {folder}")
    return {"mind": mind, "files_replaced": replaced, "held_not_touched": kept}


def install_memory_entry(mind: str, minds_dir: Path) -> dict:
    """Bring only this mind's memory program up to date: the tracked program files (what
    they replace is kept beside them as ``<name>.before-install-<date and time>``) and the timeout of the
    memory entry in its hook file. Nothing else is touched, so a mind with a rotation
    check of its own does not get a second one. A shell wrapper that runs the program
    keeps working, since it runs the file placed here. Raises ``ValueError`` saying why
    when the mind has no hook file, no memory entry, or a file that cannot be read."""
    home = profile_dir(mind, minds_dir).parent.parent
    config_path = home / "hooks.json"
    programs = home / "hooks"
    if not config_path.is_file():
        # A mind whose compose file names its own hook file keeps it, with its
        # programs, in the mind's own ``hooks`` folder (see ``hook_files``).
        own = hook_files(Path(minds_dir) / mind)
        if own:
            config_path, programs = own[0]
    if not config_path.is_file():
        raise ValueError(f"{mind} has no hook file at {config_path}")
    try:
        original = config_path.read_text()
        config = json.loads(original)
    except ValueError as exc:
        raise ValueError(f"{config_path} could not be read as JSON: {exc}") from exc
    if not isinstance(config, dict) or not memory_timeouts(config):
        raise ValueError(f"{config_path} has no memory entry, so its timeout could not be "
                         f"set to {MEMORY_TIMEOUT_SECONDS}")
    hooks_dir = programs
    hooks_dir.mkdir(parents=True, exist_ok=True)
    replaced = []
    for name in MEMORY_PROGRAM_FILES:
        out = hooks_dir / name
        if out.is_file() and _digest(out) == _digest(SCRIPTS_DIR / name):
            continue
        if out.is_file():
            hook_install.keep(out)
        hook_install.replace_whole(SCRIPTS_DIR / name, out)
        replaced.append(name)
    encoded = json.dumps(_with_memory_timeout(config), indent=2) + "\n"
    if encoded != original:
        hook_install.write_text_whole(config_path, encoded)
    return {"mind": mind, "files_replaced": replaced, "hook_file_changed": encoded != original,
            "missing_paths": missing_hook_paths(json.loads(encoded), minds_dir)}


def write_hooks(mind: str, minds_dir: Path,
                container_minds_dir: str = DEFAULT_CONTAINER_MINDS_DIR,
                *, python: str = "/opt/venv/bin/python",
                home: Path | None = None,
                container_hooks_dir: str | None = None) -> dict:
    """Write this mind's hook scripts and, if it has none, its hook file."""
    if not container_minds_dir.startswith("/"):
        raise ValueError(f"the container minds folder must be absolute: {container_minds_dir!r}")
    dsh_home = Path(home) if home is not None else profile_dir(mind, minds_dir).parent.parent
    hooks_dir = dsh_home / "hooks"
    # All or nothing: an existing hook file with no memory entry is refused before any
    # script or hook file is written, so a refusal leaves the mind exactly as it was.
    early = dsh_home / "hooks.json"
    if early.exists():
        try:
            current = json.loads(early.read_text())
        except ValueError as exc:
            raise ValueError(f"{early} could not be read as JSON: {exc}") from exc
        if isinstance(current, dict) and not memory_timeouts(current):
            raise ValueError(f"{early} has no memory entry, so its timeout could not be set to "
                             f"{MEMORY_TIMEOUT_SECONDS}; nothing was written")
    hooks_dir.mkdir(parents=True, exist_ok=True)
    for script in SCRIPTS:
        target = hooks_dir / script
        if target.is_file() and _digest(target) != _digest(SCRIPTS_DIR / script):
            hook_install.keep(target)
        hook_install.replace_whole(SCRIPTS_DIR / script, target)
    in_container = (container_hooks_dir or
                    (str(dsh_home) if home is not None else
                     f"{container_minds_dir.rstrip('/')}/{mind}/.dsh/hooks"))
    config_path = dsh_home / "hooks.json"
    managed_scripts = {
        f"{in_container.rstrip('/')}/{name}"
        for name in ("rotation_check.py", "rotation_fire.py")
    }
    if config_path.exists():
        original = config_path.read_text()
        existing = json.loads(original)
        if not isinstance(existing, dict):
            raise ValueError(f"dsh hooks configuration must be a JSON object: {config_path}")
        generated = hooks_config(in_container, python=python)
        merged = _merge_rotation_hooks(existing, generated, managed_scripts)
        merged = _with_memory_timeout(merged)
        encoded = json.dumps(merged, indent=2) + "\n"
        written = encoded != original
    else:
        generated = hooks_config(in_container, python=python)
        encoded = json.dumps(generated, indent=2) + "\n"
        written = True
    if written:
        hook_install.write_text_whole(config_path, encoded)
    missing = missing_hook_paths(json.loads(encoded), Path(minds_dir)) if home is None else []
    return {
        "missing_paths": missing,
        "mind": mind,
        "hooks_dir": str(hooks_dir),
        "hooks_config": str(config_path),
        "hooks_config_written": written,
        "scripts": list(SCRIPTS),
        "hooks_dir_in_container": in_container,
    }


def _report_missing(mind: str, result: dict) -> int:
    """Say, by mind and entry, each hook entry whose file is not there; 3 if any."""
    for line in result.get("missing_paths") or []:
        print(f"ERROR: {mind}: a hook entry runs a file that is not there: {line}",
              file=sys.stderr)
    return 3 if result.get("missing_paths") else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m minds.harness.dsh_hooks",
        description="Write <out>/<mind>/.dsh/hooks/ and <out>/<mind>/.dsh/hooks.json.",
    )
    parser.add_argument("--mind", required=False, default="", help="the mind's folder name")
    parser.add_argument("--out", required=True, type=Path,
                        help="the minds folder the mind's own folder sits in")
    parser.add_argument("--container-minds-dir", default=DEFAULT_CONTAINER_MINDS_DIR,
                        help="where the mind's container sees that minds folder")
    parser.add_argument("--python", default="/opt/venv/bin/python",
                        help="the mind application's Python interpreter for policy hooks")
    parser.add_argument("--check", action="store_true",
                        help="change nothing; list every mind in --out whose memory "
                             "entry timeout or memory program differs, and exit 1 if any does")
    parser.add_argument("--programs-only", action="store_true",
                        help="bring only this mind's log reader, dsh saver and rotation programs "
                             "up to date, leaving a rotation check held on purpose, its hook file "
                             "and its shell wrappers as they are")
    parser.add_argument("--memory-entry-only", action="store_true",
                        help="bring only this mind's memory program and its entry's timeout "
                             "up to date, for a mind that keeps hooks of its own")
    args = parser.parse_args(argv)
    if args.check:
        wrong, held = program_report(args.out)
        drift = timeout_drift(args.out) + program_drift(args.out) + wrong + path_drift(args.out)
        for line in drift:
            print(f"WARNING: {line}")
        for line in held:
            print(f"HELD: {line}")
        faults = foreign_folder_notes(args.out)
        for line in faults:
            print(f"WARNING: {line}")
        drift = drift + faults
        return 1 if drift else 0
    if not args.mind:
        parser.error("--mind is required unless --check is given")
    if args.programs_only:
        try:
            print(json.dumps(install_programs(args.mind, args.out)))
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}))
            print(f"ERROR: {args.mind}: the programs were NOT brought up to date: {exc}", file=sys.stderr)
            return 3
        return 0
    if args.memory_entry_only:
        try:
            result = install_memory_entry(args.mind, args.out)
            print(json.dumps(result))
        except (ValueError, OSError) as exc:
            print(json.dumps({"error": str(exc)}))
            print(f"ERROR: {args.mind}: the memory program and its timeout were NOT "
                  f"brought up to date: {exc}", file=sys.stderr)
            return 3
        return _report_missing(args.mind, result)
    try:
        result = write_hooks(args.mind, args.out, args.container_minds_dir,
                             python=args.python)
    except (ValueError, OSError) as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    print(json.dumps(result))
    return _report_missing(args.mind, result)


if __name__ == "__main__":
    sys.exit(main())
