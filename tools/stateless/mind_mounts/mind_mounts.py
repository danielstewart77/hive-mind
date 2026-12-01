#!/usr/bin/env python3
"""Which minds on this machine can read a secret that is not their own.

    mind_mounts.py check [--root DIR] [--compose FILE ...] [--env-file FILE]
                         [--key-root DIR] [--secret PATH ...]
                         [--operators NAME_OR_ID,...] [--strict-pending] [--map HOST=LOCAL ...]

Feature 834, requirement 33. A mind that does not hold the operator role may
see its own mind folder, its own key folder and a copy of the code with no
secret in it, and is handed no credential at all: its one key is a file. This
reads each mind's container file and names every mind that breaks that, with
the line that does.

What it lists, for a mind without the operator role:

- a mount whose source is, contains or lies inside: an install settings file
  (`.env`, `.env.<anything>`, `*.env`, `secrets.env`, in the install root, in
  `nervous-system/`, in each of `modules/*/`), the shared keyring, the services' data folders and the installer's `state/`,
  the key root (any key folder but its own), another mind's folder, the
  host's Docker socket, or a path named with `--secret`. A secret inside a
  mounted folder does not count when the same file hides it: a `tmpfs` on, or
  `/dev/null` mounted over, the place it would appear in the container (so the
  checkout root is listed only if it carries a settings file or another mind's
  folder that nothing hides);
- a mount of a file named `session_token`;
- an `env_file`, or an environment entry whose name says it is a credential
  (token, secret, password, key, database address ...) and that is not empty.
  The mind's one key reaches it as the file named by `MIND_KEY_FILE`, which is
  not a credential and is allowed.

Operator minds are never limited in that: they are left out of the findings and
named under `operators`, with one exception that holds for every mind, the
operator role or not: no mind may reach the Hive Tools source (`modules/hive-tools`
in the install and in any clone of it), because that is where a person approves
what a mind may do. A mount that brings it in is a finding unless a `tmpfs`
hides it. Which minds are operators is read from the hive database
(`HIVE_DATABASE_URL`, tables board.mind_roles and board.roles); `--operators`
names them instead. If neither can be had the check stops with exit 2 rather
than guess.

A value is never printed: an environment entry is shown by name only, a mount
as written in the file.

`pending` holds what the check sees and does not fail on; nothing is pending
now (a bot presents its mind's own key, read from the mind's key folder).

Prints one JSON object on stdout. Exit 0 when no mind without the operator role
is listed; exit 1 when one is; exit 2 (the same JSON shape with `error`) when it
could not run.

Where relative paths and `${VARIABLES}` point: a variable is read from the
environment, then from `--env-file` (default `<root>/.env`); a path left
relative is relative to the compose file; `HOST_PROJECT_DIR` is taken as this root
and `HOST_DEV_DIR` as its parent, since the files name host paths. A path that cannot be worked out is itself a
finding: the check will not call a mount safe it cannot place.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

#: Named in the output, not failing: removed by a later story.
PENDING_ENV: dict[str, str] = {}
#: Environment names that look like credentials and are not.
ALLOWED_ENV = {"MIND_KEY_FILE", "KEY_RING", "PYTHON_KEYRING_BACKEND"}
#: The gateway's administrator credential, under every name it has been given.
#: It opens every person's conversations and mints anyone's credentials: no mind
#: holds it, the operator role or not (story 938). A mind registers itself with
#: its own key and every call it makes uses it.
ADMIN_ENV = ("COMMS_ADMIN_BEARER_TOKEN", "COMMS_ADMIN_TOKEN", "HIVEMIND_ADMIN_TOKEN",
             "GATEWAY_ADMIN_TOKEN", "ADMIN_BEARER_TOKEN")
_CREDENTIAL_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|BEARER|CREDENTIAL|DATABASE_URL|DATABASE_URI|DSN|API_?KEY|ACCESS_KEY|PRIVATE_KEY|_PAT$|_KEY$|^KEY$")
#: Names that carry the word but name a setting, not a secret.
_NOT_CREDENTIAL_SUFFIX = ("_KEYRING_KEY", "_CONFIGURES_TOOLS")
_DOCKER_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")
_SKIP_SUFFIXES = (".example", ".sample", ".template", ".dist")
#: Folders of a minds/ directory that are not a mind.
_NOT_MINDS = {"example", "harness", "__pycache__"}


class Stop(Exception):
    """The check could not run; nothing was concluded."""


# ── ${VARIABLE} resolution ────────────────────────────────────────────


def _env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[name] = value
    return out


class Unresolved(Exception):
    pass


def expand(text: str, env: dict[str, str]) -> str:
    """Compose's `${NAME}`, `${NAME:-default}`, `${NAME-default}` and
    `${NAME:?message}`, defaults nested. A required name with no value raises
    `Unresolved`."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("${", i):
            depth, j = 1, i + 2
            while j < len(text) and depth:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 1
            if depth:
                raise Unresolved(text)
            body = text[i + 2:j - 1]
            m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?])(.*))?$", body, re.S)
            if not m:
                raise Unresolved(text)
            name, op, arg = m.groups()
            value = env.get(name)
            if op == ":-":
                out.append(value if value else expand(arg, env))
            elif op == "-":
                out.append(value if value is not None else expand(arg, env))
            elif op and op.endswith("?"):
                if not value:
                    raise Unresolved(name)
                out.append(value)
            else:
                if value is None:
                    raise Unresolved(name)
                out.append(value)
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


# ── paths ─────────────────────────────────────────────────────────────


def _norm(path: str | Path, root: Path, maps: list[tuple[str, str]] = ()) -> str:
    p = os.path.expanduser(str(path))
    if not os.path.isabs(p):
        p = os.path.join(str(root), p)
    p = os.path.normpath(p)
    for host, local in maps:
        if _within(p, host):
            p = os.path.normpath(os.path.join(local, os.path.relpath(p, host)))
            break
    return os.path.realpath(p)


def _within(inner: str, outer: str) -> bool:
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _settings_files(tree: Path) -> list[str]:
    found: list[str] = []
    for pattern in (".env", ".env.*", "*.env", "nervous-system/.env", "nervous-system/.env.*",
                    "nervous-system/*.env", "modules/*/.env", "modules/*/.env.*",
                    "modules/*/*.env", "state/secrets.env"):
        for hit in glob.glob(str(tree / pattern)):
            if os.path.isfile(hit) and not hit.endswith(_SKIP_SUFFIXES):
                found.append(os.path.realpath(hit))
    return sorted(set(found))


def _data_folders(tree: Path) -> list[str]:
    """Folders that hold other minds' secrets or the services' own state: the
    shared keyring, the memory store's and gateway's data, each module's data."""
    hits = [str(tree / "data" / "keyring"), str(tree / "nervous-system" / "data"),
            str(tree / "state"), *glob.glob(str(tree / "modules" / "*" / "data"))]
    return sorted({os.path.realpath(h) for h in hits if os.path.isdir(h)})


def _mind_folders(minds: Path) -> list[str]:  # noqa: D103
    if not minds.is_dir():
        return []
    return sorted(os.path.realpath(d) for d in glob.glob(str(minds / "*"))
                  if os.path.isdir(d) and os.path.basename(d) not in _NOT_MINDS
                  and os.path.isfile(os.path.join(d, "runtime.yaml")))


def _folder_case(parent: Path, name: str) -> str:
    """The folder of that name however the compose file capitalises it."""
    try:
        for entry in os.listdir(parent):
            if entry.lower() == name.lower():
                return entry
    except OSError:
        pass
    return name


class Secrets:
    """What a mind without the operator role must not reach, on this machine."""

    def __init__(self, root: Path, key_root: Path, extra: list[str]):
        self.root = root
        self.key_root = key_root
        trees = [root]
        clone = root / "repos" / "hive-mind"
        if clone.is_dir():
            trees.append(clone)
        self.files: list[tuple[str, str]] = []   # (path, reason)
        self.folders: list[tuple[str, str]] = []
        for tree in trees:
            self.files += [(f, "an install settings file") for f in _settings_files(tree)]
            self.folders += [(d, "a folder of the install's own state") for d in _data_folders(tree)]
        # A folder that holds the checkout holds its neighbours too: their
        # settings files count (the hive site's, the tools').
        for sibling in sorted(glob.glob(str(root.parent / "*")))[:300]:
            if os.path.isdir(sibling) and os.path.realpath(sibling) != str(root) \
                    and not _within(str(root), os.path.realpath(sibling)):
                self.files += [(f, "an install settings file")
                               for f in _settings_files(Path(sibling))]
        for path in extra:
            self.files.append((_norm(path, root), "a secret you named"))
        for sock in _DOCKER_SOCKETS:
            self.files.append((sock, "the host's Docker socket"))
        self.minds_dir = root / "minds"
        #: The Hive Tools source, in the install and in any clone of it: no mind
        #: may reach it, the operator role or not (story 891).
        self.tools = sorted({os.path.realpath(t / "modules" / "hive-tools")
                             for t in trees if (t / "modules" / "hive-tools").is_dir()})

    def tools_reasons(self, source: str, target: str, masks: list[str]) -> list[str]:
        """Why a mount of `source` at `target` brings the Hive Tools source into
        a mind, given the container paths `masks` that hide what is under them."""
        why: list[str] = []
        for path in self.tools:
            if _within(path, source):
                seen = os.path.normpath(os.path.join(target, os.path.relpath(path, source)))
                if target and any(_within(seen, m) and _within(m, os.path.normpath(target))
                                  for m in masks):
                    continue
                why.append(f"the Hive Tools source ({path})")
            elif _within(source, path):
                why.append(f"the Hive Tools source ({source})")
        return why

    def reasons(self, source: str, target: str, masks: list[str], mind: str) -> list[str]:
        """Why a mount of `source` at `target` reaches a secret, given the
        container paths `masks` that hide whatever is under them."""
        own_folder = os.path.realpath(self.minds_dir / _folder_case(self.minds_dir, mind))
        own_keys = os.path.realpath(self.key_root / mind)

        def hidden(inside: str) -> bool:
            if not (_within(inside, source) and target):
                return False
            seen = os.path.normpath(os.path.join(target, os.path.relpath(inside, source)))
            # A mask hides only what it is laid over: it must lie inside this
            # mount (a tmpfs on a parent is covered by the bind laid on top).
            return any(_within(seen, m) and _within(m, os.path.normpath(target))
                       for m in masks)

        why: list[str] = []
        for path, reason in (*self.files, *self.folders):
            if _within(path, own_folder):
                continue
            if _within(path, source):
                if not hidden(path):
                    why.append(f"{reason} ({path})")
            elif _within(source, path) and os.path.isdir(path):
                why.append(f"{reason} ({path})")
        for other in _mind_folders(self.minds_dir):
            if other == own_folder:
                continue
            if _within(other, source):
                if not hidden(other):
                    why.append(f"another mind's folder ({other})")
            elif _within(source, other):
                why.append(f"another mind's folder ({other})")
        if os.path.isfile(os.path.join(source, ".credentials.json")) \
                and not _within(source, own_folder):
            why.append(f"a login on the host ({source}/.credentials.json)")
        keys = os.path.realpath(self.key_root)
        if not os.path.isdir(keys):
            pass
        elif _within(keys, source) and keys != own_keys:
            if not hidden(keys):
                why.append(f"a key folder that is not its own ({keys})")
        elif _within(source, keys) and not _within(source, own_keys):
            why.append(f"a key folder that is not its own ({source})")
        return why


# ── the container files ───────────────────────────────────────────────


def _split_volume(text: str) -> list[str]:
    """`source:target:mode` split on the colons that are not inside `${...}`."""
    parts, buf, depth = [], [], 0
    for i, ch in enumerate(text):
        if text.startswith("${", i):
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
        if ch == ":" and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _volumes(service: dict) -> list[tuple[str, str, str]]:
    """(source as written, target, entry text) of every host path a service mounts."""
    out: list[tuple[str, str, str]] = []
    for entry in service.get("volumes") or []:
        if isinstance(entry, dict):
            if entry.get("type") == "bind" and entry.get("source"):
                out.append((str(entry["source"]), str(entry.get("target") or ""),
                            json.dumps(entry, sort_keys=True)))
            continue
        text = str(entry)
        parts = _split_volume(text)
        source = parts[0]
        target = parts[1] if len(parts) > 1 else ""
        if source and (source[0] in "/.~$"):
            out.append((source, target, text))
        # a name with none of those is a named volume: not a host path
    return out


def _tmpfs(service: dict) -> list[str]:
    raw = service.get("tmpfs") or []
    raw = [raw] if isinstance(raw, (str, dict)) else raw
    out = []
    for t in raw:
        if isinstance(t, dict):
            if t.get("target"):
                out.append(os.path.normpath(str(t["target"])))
        else:
            out.append(os.path.normpath(str(t).split(":")[0]))
    return out


def _environment(service: dict) -> list[tuple[str, str, bool]]:
    """(name, text shown, has a value) for each environment entry."""
    env = service.get("environment") or []
    out = []
    if isinstance(env, dict):
        for name, value in env.items():
            # A null value passes the host's own value through: treated as set.
            has = value is None or str(value).strip() != ""
            out.append((str(name), str(name), has))
        return out
    for item in env:
        name, sep, value = str(item).partition("=")
        # `NAME` alone passes the host's value through: treated as set.
        out.append((name, name, (value.strip() != "") if sep else True))
    return out


def _line_of(text: str, needle: str) -> int | None:
    for number, line in enumerate(text.splitlines(), 1):
        if needle and needle in line:
            return number
    return None


def _mind_services(path: Path, known: set[str] = frozenset()) -> list[tuple[str, dict, str]]:
    try:
        raw = path.read_text()
        doc = yaml.safe_load(raw) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise Stop(f"cannot read {path}: {exc}") from exc
    if not isinstance(doc, dict):
        raise Stop(f"{path} is not a compose file")
    services = doc.get("services") or {}
    if not isinstance(services, dict):
        raise Stop(f"{path} has a services section that is not a mapping")
    # A service is a mind's when it declares MIND_NAME or is named like a mind
    # folder of this install: an override file that only adds a mount to a
    # mind's service is exactly where a secret would slip in.
    return [(key, service, raw) for key, service in services.items()
            if isinstance(service, dict)
            and ("MIND_NAME" in {n for n, _, _ in _environment(service)}
                 or str(key).lower() in known)]


def _mind_name(service: dict, env: dict[str, str], key: str) -> str:
    environment = service.get("environment") or []
    pairs = environment.items() if isinstance(environment, dict) else \
        (str(e).partition("=")[::2] for e in environment)
    for name, value in pairs:
        if name == "MIND_NAME" and value:
            try:
                return expand(str(value), env)
            except Unresolved:
                break
    return key


def _mind_id(service: dict, env: dict[str, str], root: Path, name: str) -> str:
    environment = service.get("environment") or []
    pairs = environment.items() if isinstance(environment, dict) else \
        (str(e).partition("=")[::2] for e in environment)
    for var, value in pairs:
        if var == "MIND_ID" and value:
            try:
                return expand(str(value), env)
            except Unresolved:
                break
    try:
        runtime = yaml.safe_load((root / "minds" / name / "runtime.yaml").read_text()) or {}
        return str(runtime.get("mind_id") or name) if isinstance(runtime, dict) else name
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return name


# ── who holds the operator role ───────────────────────────────────────


async def _operator_ids(dsn: str) -> set[str]:
    import asyncpg

    conn = await asyncpg.connect(dsn, timeout=15)
    try:
        rows = await conn.fetch(
            "SELECT m.mind_id FROM board.mind_roles m "
            "JOIN board.roles r ON r.id = m.role_id WHERE r.slug = 'operator'")
    finally:
        await conn.close()
    return {str(r["mind_id"]) for r in rows}


def operators(named: str | None) -> set[str]:
    if named is not None:
        return {n.strip() for n in named.split(",") if n.strip()}
    dsn = (os.environ.get("HIVE_DATABASE_URL") or "").strip()
    if not dsn:
        raise Stop("cannot tell which minds hold the operator role: HIVE_DATABASE_URL "
                   "is unset (or name them with --operators)")
    try:
        return asyncio.run(_operator_ids(dsn))
    except Exception as exc:
        raise Stop(f"cannot read the operator role from the hive database "
                   f"({type(exc).__name__}); name them with --operators") from exc


# ── the check ─────────────────────────────────────────────────────────


def check(root: Path, compose_files: list[Path], env_file: Path | None,
          key_root: Path | None, extra_secrets: list[str],
          operator_set: set[str], maps: list[tuple[str, str]] = ()) -> dict[str, Any]:
    env = {**_env_file(env_file or root / ".env"), **os.environ}
    # Where this machine's paths are, as the compose files name them: the
    # install folder (HOST_PROJECT_DIR) is this root, whatever the host calls it.
    maps = [*maps]
    if env.get("HOST_PROJECT_DIR"):
        maps.append((os.path.normpath(env["HOST_PROJECT_DIR"]), str(root)))
    if env.get("HOST_DEV_DIR"):
        maps.append((os.path.normpath(env["HOST_DEV_DIR"]), str(root.parent)))
    keys = key_root or (Path(env["HOST_KEY_DIR"]) if env.get("HOST_KEY_DIR") else root / "keys")
    secrets = Secrets(root, Path(_norm(keys, root, maps)), extra_secrets)
    findings: list[dict] = []
    pending: list[dict] = []
    skipped: list[str] = []
    checked: list[str] = []

    minds_dir = root / "minds"
    known = ({p.name.lower() for p in minds_dir.iterdir() if p.is_dir()}
             if minds_dir.is_dir() else set())
    for path in compose_files:
        for key, service, raw in _mind_services(path, known):
            name = _mind_name(service, env, key)
            ident = _mind_id(service, env, root, name)
            is_operator = ident in operator_set or name in operator_set
            if is_operator:
                skipped.append(name)
            else:
                checked.append(name)

            def add(into: list, kind: str, entry: str, reason: str) -> None:
                # One finding per line of the file; its reasons are listed on it.
                for found in into:
                    if (found["mind"], found["file"], found["entry"]) == (name, str(path), entry):
                        if reason not in found["reasons"]:
                            found["reasons"].append(reason)
                        return
                into.append({"mind": name, "file": str(path), "line": _line_of(raw, entry),
                             "entry": entry, "kind": kind, "reasons": [reason]})

            volumes = _volumes(service)
            # What hides a place in the container: a tmpfs on it, or /dev/null
            # mounted over it.
            masks = _tmpfs(service) + [os.path.normpath(t) for s_, t, _ in volumes
                                       if os.path.normpath(s_) == "/dev/null" and t]
            # The Hive Tools source is out of reach of every mind, the operator
            # role or not: it is where a person approves what a mind may do.
            for source, target, text in volumes:
                try:
                    where = _norm(expand(source, env), path.parent, maps)
                except Unresolved:
                    continue
                for why in secrets.tools_reasons(where, target, masks):
                    add(findings, "mount", text, f"reaches {why}")
            # The administrator credential is no mind's, the operator role or not.
            for var, text, has_value in _environment(service):
                if var in ADMIN_ENV and has_value:
                    add(findings, "environment", text,
                        "is handed the gateway's administrator credential: no mind holds it, "
                        "the operator role or not (value not shown)")
            if is_operator:
                continue
            for source, target, text in volumes:
                if os.path.basename(source.rstrip("/")) == "session_token":
                    add(findings, "mount", text, "mounts a session_token file: not its one key")
                try:
                    where = _norm(expand(source, env), path.parent, maps)
                except Unresolved as exc:
                    add(findings, "mount", text,
                        f"cannot work out where this points ({exc}); it is not called safe")
                    continue
                if os.path.normpath(source) == "/dev/null":
                    continue
                for why in secrets.reasons(where, target, masks, name):
                    add(findings, "mount", text, f"reaches {why}")
            for follow in ("volumes_from", "extends"):
                if service.get(follow):
                    add(findings, "mount", follow,
                        f"uses {follow}: mounts it brings in are not followed, so it is not called safe")
            if service.get("env_file"):
                add(findings, "environment", "env_file",
                    "is handed a settings file as its environment")
            for var, text, has_value in _environment(service):
                if not has_value or var in ALLOWED_ENV or var.endswith(_NOT_CREDENTIAL_SUFFIX):
                    continue
                if var in PENDING_ENV:
                    add(pending, "environment", text, PENDING_ENV[var])
                elif var in ADMIN_ENV:
                    continue      # named above, for every mind
                elif _CREDENTIAL_NAME.search(var.upper()):
                    add(findings, "environment", text,
                        "is handed a credential that is not its one key file (value not shown)")
    if not checked and not skipped:
        raise Stop(f"found no mind container file to check under {root}: wrong --root?")
    return {"ok": not findings, "root": str(root), "checked": sorted(set(checked)),
            "operators": sorted(set(skipped)), "findings": findings, "pending": pending}


MASK = "size=1k,mode=0"


def hide_tools(root: Path, compose_files: list[Path], env_file: Path | None,
               maps: list[tuple[str, str]] = (), write: bool = False) -> dict[str, Any]:
    """For every mind container file, the `tmpfs` entries that would hide the Hive
    Tools source from it, and with `write` put them in. Only entries to add are
    written; nothing else in the file changes. A mount that is the tools' source
    itself (or inside it) cannot be hidden by a mask and is reported, to be
    removed by hand."""
    env = {**_env_file(env_file or root / ".env"), **os.environ}
    maps = [*maps]
    if env.get("HOST_PROJECT_DIR"):
        maps.append((os.path.normpath(env["HOST_PROJECT_DIR"]), str(root)))
    if env.get("HOST_DEV_DIR"):
        maps.append((os.path.normpath(env["HOST_DEV_DIR"]), str(root.parent)))
    secrets = Secrets(root, root / "keys", [])
    minds_dir = root / "minds"
    known = ({p.name.lower() for p in minds_dir.iterdir() if p.is_dir()}
             if minds_dir.is_dir() else set())
    changes: list[dict] = []
    for path in compose_files:
        raw = path.read_text()
        added: dict[str, list[str]] = {}
        for key, service, _ in _mind_services(path, known):
            masks = _tmpfs(service) + [os.path.normpath(t) for s_, t, _ in _volumes(service)
                                       if os.path.normpath(s_) == "/dev/null" and t]
            for source, target, text in _volumes(service):
                try:
                    where = _norm(expand(source, env), path.parent, maps)
                except Unresolved as exc:
                    changes.append({"mind": key, "file": str(path), "entry": text,
                                    "problem": f"cannot work out where this points ({exc})"})
                    continue
                for tools in secrets.tools:
                    if _within(where, tools):
                        changes.append({"mind": key, "file": str(path), "entry": text,
                                        "problem": "mounts the tools' source itself or a folder in it: "
                                                   "remove this mount"})
                    elif _within(tools, where):
                        seen = os.path.normpath(os.path.join(
                            target, os.path.relpath(tools, where)))
                        if any(_within(seen, m) and _within(m, os.path.normpath(target))
                               for m in masks):
                            continue
                        entry = f"{seen}:{MASK}"
                        if entry not in added.setdefault(key, []):
                            added[key].append(entry)
        if added and write:
            path.write_text(_add_tmpfs(raw, added))
        for key, entries in added.items():
            changes.append({"mind": key, "file": str(path), "add": entries, "written": write})
    return {"ok": not any("problem" in c for c in changes), "changes": changes}


def _add_tmpfs(raw: str, added: dict[str, list[str]]) -> str:
    """The file with each entry added to its service's `tmpfs` list, or a new
    `tmpfs` list put after its `volumes` list. Every other line is untouched."""
    lines = raw.splitlines(keepends=True)
    for service, entries in added.items():
        s_at = next((i for i, l in enumerate(lines)
                     if re.fullmatch(rf"\s+{re.escape(service)}:\s*", l.rstrip("\n"))), None)
        if s_at is None:
            raise Stop(f"cannot find the service {service} to edit")
        s_indent = len(lines[s_at]) - len(lines[s_at].lstrip())
        end = len(lines)
        for i in range(s_at + 1, len(lines)):
            if lines[i].strip() and not lines[i].lstrip().startswith("#") \
                    and len(lines[i]) - len(lines[i].lstrip()) <= s_indent:
                end = i
                break
        def find(key: str) -> tuple[int, int, str] | None:
            for i in range(s_at + 1, end):
                if re.fullmatch(rf"\s*{key}:\s*", lines[i].rstrip("\n")):
                    k_indent = len(lines[i]) - len(lines[i].lstrip())
                    stop, item = i + 1, " " * (k_indent + 2)
                    for j in range(i + 1, end):
                        if not lines[j].strip():
                            continue
                        ind = len(lines[j]) - len(lines[j].lstrip())
                        # A list may sit at its key's own indent (`volumes:` then
                        # `- x` under it, as yaml.safe_dump writes it).
                        if lines[j].lstrip().startswith("#"):
                            continue
                        if ind < k_indent or (ind == k_indent and not lines[j].lstrip().startswith("-")):
                            break
                        if lines[j].lstrip().startswith("-"):
                            item = lines[j][:ind]
                        stop = j + 1
                    return i, stop, item
            return None
        block = find("tmpfs")
        if block:
            _, stop, item = block
            lines[stop:stop] = [f"{item}- {e}\n" for e in entries]
            continue
        vols = find("volumes")
        if vols is None:
            raise Stop(f"{service} has no volumes list to put the tmpfs list after")
        v_at, stop, item = vols
        k_indent = " " * (len(lines[v_at]) - len(lines[v_at].lstrip()))
        lines[stop:stop] = [f"{k_indent}tmpfs:\n"] + [f"{item}- {e}\n" for e in entries]
    return "".join(lines)


_ADMIN_LINE = re.compile(r"""^\s*(?:-\s*)?["']?(%s)["']?\s*[=:]""" % "|".join(ADMIN_ENV))


def _admin_name(line: str) -> str | None:
    """The administrator variable a line of a container file or an env file sets,
    in list style (`- NAME=...`), dictionary style (`NAME: ...`) or plain
    `NAME=...`; None for any other line."""
    found = _ADMIN_LINE.match(line)
    return found.group(1) if found else None


def drop_admin_from_env_files(paths: list[Path], write: bool = False) -> list[dict]:
    """Remove the administrator credential's line from plain env files (the
    Skippy and Mordecai ones the console's credentials page lists). The value is
    never read or printed. An unreadable file is a problem on the report, never
    skipped quietly."""
    changes = []
    for path in paths:
        try:
            lines = path.read_text().splitlines(keepends=True)
        except OSError as exc:
            changes.append({"file": str(path), "removed": [], "written": False,
                            "problem": f"cannot read it: {exc}"})
            continue
        kept = [l for l in lines if not _admin_name(l)]
        removed = [n for n in map(_admin_name, lines) if n]
        if not removed:
            continue
        problem = None
        if write:
            try:
                path.write_text("".join(kept))
            except OSError as exc:
                problem = f"cannot write it: {exc}"
        changes.append({"file": str(path), "removed": removed,
                        "written": write and problem is None, **({"problem": problem} if problem else {})})
    return changes


def drop_admin(root: Path, compose_files: list[Path], write: bool = False,
               env_files: list[Path] = ()) -> dict[str, Any]:
    """Remove the administrator credential's line from every mind's container
    file (a dry run unless `write`). Only those lines go, nothing else changes,
    and a result that no longer parses is never written. The value is never read
    or printed."""
    minds_dir = root / "minds"
    known = ({p.name.lower() for p in minds_dir.iterdir() if p.is_dir()}
             if minds_dir.is_dir() else set())
    changes: list[dict] = []
    for path in compose_files:
        if not _mind_services(path, known):
            continue
        out, removed = [], []
        for line in path.read_text().splitlines(keepends=True):
            name = _admin_name(line)
            if name:
                removed.append(name)
                continue
            out.append(line)
        if removed:
            text = "".join(out)
            try:
                yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise Stop(f"removing the line from {path} would leave it unreadable: {exc}") from exc
            if write:
                path.write_text(text)
            changes.append({"file": str(path), "removed": removed, "written": write})
    changes += drop_admin_from_env_files(list(env_files), write)
    return {"ok": not any(c.get("problem") for c in changes), "changes": changes}


def _default_compose(root: Path) -> list[Path]:
    files = sorted(Path(p) for p in glob.glob(str(root / "minds" / "*" / "container" / "compose.yaml")))
    stack = root / "docker-compose.yml"
    return ([stack] if stack.is_file() else []) + files


def _parser() -> argparse.ArgumentParser:
    class _P(argparse.ArgumentParser):
        def error(self, message: str) -> None:  # type: ignore[override]
            print(json.dumps({"error": f"{self.prog}: {message}", "kind": "UsageError"}))
            raise SystemExit(2)

    p = _P(prog="mind_mounts.py")
    sub = p.add_subparsers(dest="command", required=True, parser_class=_P)
    c = sub.add_parser("check")
    c.add_argument("--root", default=str(Path(__file__).resolve().parents[3]))
    c.add_argument("--compose", action="append", default=[])
    c.add_argument("--env-file")
    c.add_argument("--key-root")
    c.add_argument("--secret", action="append", default=[])
    c.add_argument("--operators")
    h = sub.add_parser("hide-tools", help="hide the Hive Tools source from every mind's "
                       "container file (a dry run unless --write)")
    h.add_argument("--root", default=str(Path(__file__).resolve().parents[3]))
    h.add_argument("--compose", action="append", default=[])
    h.add_argument("--env-file")
    h.add_argument("--map", action="append", default=[], metavar="HOST=LOCAL")
    h.add_argument("--write", action="store_true", help="really edit the files")
    d = sub.add_parser("drop-admin", help="remove the gateway administrator credential from "
                       "every mind's container file (a dry run unless --write)")
    d.add_argument("--root", default=str(Path(__file__).resolve().parents[3]))
    d.add_argument("--compose", action="append", default=[])
    d.add_argument("--env-file", action="append", default=[],
                   help="a plain env file to remove it from too (the Skippy and Mordecai "
                        "ones the credentials page lists); repeatable")
    d.add_argument("--write", action="store_true", help="really edit the files")
    c.add_argument("--strict-pending", action="store_true",
                   help="also fail on what `pending` lists")
    c.add_argument("--map", action="append", default=[], metavar="HOST=LOCAL",
                   help="a host folder as the compose files name it, and where it is "
                        "here (HOST_PROJECT_DIR and HOST_DEV_DIR are mapped on their own)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "drop-admin":
        try:
            root = Path(os.path.realpath(args.root))
            files = [Path(f) for f in args.compose] or _default_compose(root)
            report = drop_admin(root, files, args.write, [Path(f) for f in args.env_file])
        except Stop as exc:
            print(json.dumps({"error": str(exc), "kind": "Stop"}))
            return 2
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    if args.command == "hide-tools":
        try:
            root = Path(os.path.realpath(args.root))
            files = [Path(f) for f in args.compose] or _default_compose(root)
            report = hide_tools(root, files, Path(args.env_file) if args.env_file else None,
                                [tuple(m.split("=", 1)) for m in args.map], args.write)
        except Stop as exc:
            print(json.dumps({"error": str(exc), "kind": "Stop"}))
            return 2
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    try:
        root = Path(os.path.realpath(args.root))
        files = [Path(f) for f in args.compose] or _default_compose(root)
        report = check(root, files, Path(args.env_file) if args.env_file else None,
                       Path(args.key_root) if args.key_root else None,
                       args.secret, operators(args.operators),
                       [tuple(m.split("=", 1)) for m in args.map])
        if args.strict_pending and report["pending"]:
            report["ok"] = False
    except Stop as exc:
        print(json.dumps({"error": str(exc), "kind": "Stop"}))
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
