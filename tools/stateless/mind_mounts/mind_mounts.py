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
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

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


#: What an operator runs or trusts, so what no mind without the operator role may
#: be able to write, even though it keeps write access to the checkout and the dev
#: folder for its work (feature 834, Daniel 7:27 and 7:40 PM, 29 November 2026).
#: Each is laid over read-only on top of the writable mount (Docker puts the more
#: specific mount above the wider one). Paths are relative to the hive-mind
#: checkout, or to the Dev folder; `*` matches within one folder. Each entry says
#: how it was found. This one list is also in the console (modules/hive/src/
#: mind_mounts.py); a test keeps the two equal.
PROTECTED_IN_CHECKOUT: tuple[tuple[str, str], ...] = (
    ("docker-compose*.yml", "the stack file and the compose files: `docker compose` is run from them by every operator and by Hive Tools"),
    ("docker-compose*.yaml", "the same, spelled .yaml"),
    ("compose.yaml", "a file `docker compose` reads from this folder when no stack file is named: a mind that could create it would change what an operator starts"),
    ("compose.yml", "the same, spelled .yml"),
    ("compose.override.yml", "read beside compose.yaml or compose.yml: a mind that could create it would change what an operator starts"),
    ("compose.override.yaml", "the same, spelled .yaml"),
    ("modules/*/docker-compose*.yml", "each service's own compose file (console, terminal, tools): the release docs run `docker compose -f` on them"),
    ("minds/*/container", "every mind's container file: it defines that mind's mounts, so a mind that could edit it could remove its own protection"),
    ("modules/hive-tools", "Hive Tools and its source: the human-approval boundary, and the only holder of the Docker socket"),
    ("modules/hive/src", "the console's own source: the console runs it from this bind mount, and it holds every key of the hive; a mind that could edit it could be made to run any of it (review 887, J6)"),
    ("nervous-system", "the gateway and the memory store: they run from this bind mount, so a mind that could edit it could run code as every service on the hive (review 887, J6)"),
    ("core", "the hive's core library, imported by the gateway, the console and every mind's own startup: a mind that could edit it could run code wherever it is imported (review 887, J6)"),
    ("installer", "the installer: an operator runs it with the host's authority (installer/install.sh)"),
    ("scripts", "the release and hook scripts: scripts/release.sh, install-hooks.sh, pre-push.sh, modules.sh are run by an operator"),
    ("tools/stateless/mind_mounts", "the check programs: this check and its rewrite command"),
    ("tools/stateless/release_record", "the release record, run to prove what is installed"),
    ("tools/stateless/key_migration", "the key migration an operator runs on every mind"),
    ("tools/stateless/stash_recreate", "the recreate door an operator and Stash run"),
    (".git", "the whole Git folder: its hooks and configuration run on the next git command; a single-file mount is dropped, so the folder is protected"),
    (".gitmodules", "the submodule list: where an operator's release fetches code from"),
    ("pre-push*", "the loose copies of the pre-push hook in the checkout's root"),
)
#: The five names in the checkout's top folder that `docker compose` reads when no
#: file is named. Each must exist, be mounted read-only into every mind that mounts
#: the checkout writable, and carry the immutable flag on the host (without it,
#: deleting or replacing the file on the host silently removes the mount inside a
#: running container). Only root sets the flag; nothing here does.
#: Taken from PROTECTED_IN_CHECKOUT, so it cannot drift from it: every plain name
#: there that starts `compose.`, and the one override the stack file's pattern covers.
TOP_COMPOSE_NAMES: tuple[str, ...] = (
    *(p for p, _ in PROTECTED_IN_CHECKOUT if p.startswith("compose.") and "*" not in p),
    "docker-compose.override.yml",
)
PROTECTED_IN_DEV: tuple[tuple[str, str], ...] = (
    ("hive-edge-minds", "the edge repository's working copy: the code Skippy, Mordecai and the other edge minds run"),
)
#: Container settings that give a container the host's power. Never for a mind
#: without the operator role.
_PRIVILEGE_KEYS = ("privileged", "cap_add", "devices", "device_cgroup_rules", "userns_mode")
_HOST_NAMESPACE_KEYS = ("pid", "network_mode", "ipc", "uts")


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


def _writable(entry: Any) -> bool:
    """Whether a volume entry as written lets the container write it. Read-only
    is only the exact word `ro` among the options, or `read_only: true`; anything
    else, including a missing mode, is writable."""
    if isinstance(entry, dict):
        return not entry.get("read_only")
    parts = _split_volume(str(entry))
    options = parts[2].split(",") if len(parts) > 2 else []
    return "ro" not in options


def _volume_entries(service: dict) -> list[tuple[str, str, str, bool, bool]]:
    """(source as written, target, entry text, writable, is_host_path) of every
    volume, named volumes included."""
    out = []
    for entry in service.get("volumes") or []:
        if isinstance(entry, dict):
            source, target = str(entry.get("source") or ""), str(entry.get("target") or "")
            text = json.dumps(entry, sort_keys=True)
            host = entry.get("type") == "bind"
        else:
            text = str(entry)
            parts = _split_volume(text)
            source, target = parts[0], (parts[1] if len(parts) > 1 else "")
            host = bool(source) and source[0] in "/.~$"
        out.append((source, target, text, _writable(entry), host))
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
    # The long form of a volume entry that names its type: an empty mount too.
    for entry in service.get("volumes") or []:
        if isinstance(entry, dict) and entry.get("type") == "tmpfs" and entry.get("target"):
            out.append(os.path.normpath(str(entry["target"])))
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


def _line_of(text: str, needle: str, service: str | None = None,
             key: str | None = None) -> int | None:
    """The line of the first one holding `needle`, or with `key` the first
    `key:` line, looked for inside the service's own lines when `service` is
    given, so a second mind in a file is not given the first one's line."""
    lines = text.splitlines()
    first, last = 0, len(lines)
    if service is not None:
        try:
            first, last = _service_range(
                [l + "\n" for l in lines], service)
        except Stop:
            return None     # not laid out as one key per line: no line is better than the wrong one
    for number in range(first, last):
        line = lines[number]
        if key is not None:
            if re.match(rf"\s*{re.escape(key)}\s*:", line):
                return number + 1
        elif needle and needle in line:
            return number + 1
    return None


def _image_line(text: str, entry: str, service: str) -> int | None:
    """The line of the mind's own `build` (or `image`) key, which is what an image
    finding is about; `entry` is that word, or the git address the build names."""
    for key in ((entry,) if entry in ("build", "image") else ("build",)):
        found = _line_of(text, "", service, key)
        if found:
            return found
    return _line_of(text, entry, service)


def _yaml_words(exc: yaml.YAMLError) -> str:
    """One plain line for a parser's complaint: where, and what it found."""
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
    where = f"line {mark.line + 1}: " if mark is not None else ""
    if "\\t" in problem or "\t" in problem:
        return f"{where}a tab is used where YAML needs spaces; replace it with spaces"
    if "single document" in problem or "single document" in str(exc):
        return ("it holds more than one document (a line of three dashes in the middle); "
                "Compose reads one, so join them or split the file")
    return f"{where}{problem}"


def _mind_services(path: Path, known: set[str] = frozenset()) -> list[tuple[str, dict, str]]:
    try:
        raw = path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise Stop(f"cannot read {path}: {exc}") from exc
    try:
        doc = yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise Stop(f"cannot read {path}: {_yaml_words(exc)}") from exc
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


# ── what an operator runs ─────────────────────────────────────────────


def _hidden_by(seen: str, masks: list[str]) -> bool:
    return any(_within(seen, m) for m in masks)


def protected_paths(root: Path, operator_folders: list[str] = ()) -> list[tuple[str, str]]:
    """(host path, why) for everything on the list that this machine has: the
    entries of PROTECTED_IN_CHECKOUT inside `root`, those of PROTECTED_IN_DEV
    beside it, and the folder of every operator mind. A pattern is matched
    against what is there; an entry with no pattern is listed only if it
    exists: a mount of a path that is not there makes Docker create it, root-owned."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(path: str, why: str) -> None:
        path = os.path.normpath(path)
        if path not in seen:
            seen.add(path)
            out.append((path, why))

    if (root / ".git").is_file():
        raise Stop(f"{root / '.git'} is a pointer file (a worktree), not a folder: a read-only "
                   "mount of a single file is silently dropped by Docker, so it cannot be "
                   "protected; run this on the main checkout, whose .git is a folder")
    for base, entries in ((root, PROTECTED_IN_CHECKOUT), (root.parent, PROTECTED_IN_DEV)):
        for pattern, why in entries:
            if any(c in pattern for c in "*?["):
                for hit in sorted(glob.glob(str(base / pattern))):
                    add(os.path.realpath(hit) if os.path.islink(hit) else hit, why)
            elif (base / pattern).exists():
                add(str(base / pattern), why)
    for folder in operator_folders:
        add(str(root / "minds" / folder), "an operator mind's own folder: its hooks, settings and code run with the operator's authority")
    return out


def uncovered(root: Path, name: str, entries: list[tuple[str, str, str, str, bool]],
              masks: list[str], operator_folders: list[str]) -> list[dict]:
    """Where a writable mount of a mind without the operator role reaches something
    an operator runs, with nothing laid over it. `entries` are (source as written,
    where it is on the host, container path, text, writable) for every host mount.
    Each result says the protected host path, why, the mount that reaches it, the
    container path it appears at (None for a mount inside it, which no overlay can
    fix)."""
    own = os.path.realpath(root / "minds" / _folder_case(root / "minds", name))
    found: list[dict] = []
    for protected, why in protected_paths(root, operator_folders):
        if _within(protected, own) and not protected.endswith("/container"):
            continue          # its own folder is its to write
        for raw, where, target, text, writable in entries:
            if not writable:
                continue
            if _within(where, protected):
                seen = None           # a writable mount of it, or inside it: no overlay can fix that
            elif _within(protected, where):
                seen = os.path.normpath(os.path.join(target, os.path.relpath(protected, where)))
            else:
                continue
            if seen is not None and _hidden_by(seen, masks):
                continue          # inside a hidden source (the tools'): nothing there to protect or mount
            if seen is not None:
                # A folder above a protected path that is not a mount of its own can be
                # renamed by the mind (a rename of a folder moves what is under it),
                # and then a new file or checker made at the old path. So every folder
                # between this writable mount and the protected path must be a mount.
                rel_parts = os.path.relpath(protected, where).split(os.sep)[:-1]
                for depth in range(1, len(rel_parts) + 1):
                    host_dir = os.path.normpath(os.path.join(where, *rel_parts[:depth]))
                    seen_dir = os.path.normpath(os.path.join(target, *rel_parts[:depth]))
                    if any(w == host_dir and tg == seen_dir for _r, w, tg, _t, _wr in entries):
                        continue
                    found.append({"protected": protected, "why": why, "text": text,
                                  "seen": seen, "raw": raw, "where": where, "ancestor": host_dir,
                                  "ancestor_seen": seen_dir})
            if seen is not None and (
                    _hidden_by(seen, masks)
                    or any(not wr and _within(seen, tg)
                           and os.path.normpath(os.path.join(w, os.path.relpath(seen, tg))) == protected
                           for _r, w, tg, _t, wr in entries)):
                continue
            found.append({"protected": protected, "why": why, "text": text, "seen": seen,
                          "raw": raw, "where": where})
    return found


# ── the five names: on the host, and inside a running mind ───────────


def _unescape(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def read_only_mounts(mountinfo: str) -> dict[str, bool]:
    """Mount point -> True when the mount there is read-only and its source is still
    there, from the text of a /proc/<pid>/mountinfo. A source that was deleted on the
    host shows as `//deleted` on the root field and counts as not protected."""
    out: dict[str, bool] = {}
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 6:
            continue
        root, point, options = _unescape(fields[3]), _unescape(fields[4]), fields[5].split(",")
        out[os.path.normpath(point)] = "ro" in options and "deleted" not in root
    return out


def docker_mountinfo(container: str) -> str | None:
    """The mountinfo of a running container's main process, read on the host; None when
    the container is not running. Any other failure stops the check: it is not called
    clean when it could not look."""
    try:
        done = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}} {{.State.Pid}}", container],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Stop(f"cannot ask Docker whether {container} is running: {exc}") from exc
    if done.returncode != 0:
        if "no such" in (done.stderr or "").lower():
            return None
        raise Stop(f"docker inspect {container} failed: {(done.stderr or done.stdout).strip()}")
    running, _, pid = done.stdout.strip().partition(" ")
    if running != "true":
        return None
    try:
        return Path(f"/proc/{pid}/mountinfo").read_text()
    except OSError as exc:
        raise Stop(f"cannot read the mounts of {container} (process {pid}): {exc}") from exc


def host_flags(path: Path) -> str:
    """The attribute letters `lsattr -d` shows for a file (raises Stop when it cannot say)."""
    try:
        done = subprocess.run(["lsattr", "-d", str(path)], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Stop(f"cannot run lsattr on {path}: {exc}") from exc
    if done.returncode != 0 or not done.stdout.split():
        raise Stop(f"lsattr {path} failed: {(done.stderr or done.stdout).strip()}")
    return done.stdout.split()[0]


class Live:
    """What the live check looks at, each a function so a test can give it a folder's
    worth of text instead of a running container."""

    def __init__(self, mountinfo: Callable[[str], str | None] = docker_mountinfo,
                 flags: Callable[[Path], str] = host_flags) -> None:
        self.mountinfo = mountinfo
        self.flags = flags


def top_names_on_host(root: Path, live: Live) -> list[dict]:
    """A finding for each of the five names that is missing from the checkout's top
    folder or no longer carries the immutable flag. Reads only; changes nothing."""
    found = []
    for name in TOP_COMPOSE_NAMES:
        path = root / name
        if not os.path.lexists(path):
            found.append({"name": name, "reason": f"{path} is missing: a mind that writes the "
                          "checkout could create it and `docker compose` would read it; root makes it"})
        elif "i" not in live.flags(path):
            found.append({"name": name, "reason": f"{path} no longer carries the immutable flag: "
                          "deleting or replacing it on the host would silently drop the read-only "
                          "mount inside every running mind; root sets it"})
    return found


def top_names_in_mind(root: Path, entries: list[tuple[str, str, str, str, bool]],
                      container: str, live: Live) -> list[dict] | None:
    """For a running mind, the places among the five names, at each path where it can
    write the checkout, with no read-only mount behind them; None when it is not running."""
    wanted: list[str] = []
    for _raw, where, target, _text, writable in entries:
        if writable and _within(str(root), where):
            base = os.path.normpath(os.path.join(target, os.path.relpath(str(root), where)))
            wanted.extend(os.path.join(base, n) for n in TOP_COMPOSE_NAMES)
    if not wanted:
        return []
    info = live.mountinfo(container)
    if info is None:
        return None
    mounts = read_only_mounts(info)
    return [{"seen": w, "name": os.path.basename(w)} for w in wanted if not mounts.get(w)]


# ── the check ─────────────────────────────────────────────────────────


def check(root: Path, compose_files: list[Path], env_file: Path | None,
          key_root: Path | None, extra_secrets: list[str],
          operator_set: set[str], maps: list[tuple[str, str]] = (),
          live: Live | None = None) -> dict[str, Any]:
    named_writers: dict[str, list[str]] = {}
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
    override_reachers: list[str] = []
    not_running: list[str] = []

    minds_dir = root / "minds"
    known = ({p.name.lower() for p in minds_dir.iterdir() if p.is_dir()}
             if minds_dir.is_dir() else set())
    # Every operator mind's folder is on the list. A folder is an operator's when its
    # name or the mind id in its runtime.yaml is in the operator set: that finds
    # Skippy and Mordecai too, who have no container file.
    operator_folders: list[str] = []
    if minds_dir.is_dir():
        for folder in sorted(p for p in minds_dir.iterdir() if p.is_dir() and p.name not in _NOT_MINDS):
            if folder.name in operator_set or folder.name.lower() in operator_set \
                    or _mind_id({}, env, root, folder.name) in operator_set:
                operator_folders.append(folder.name)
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
                into.append({"mind": name, "file": str(path),
                             "line": _image_line(raw, entry, key) if kind == "image"
                             else _line_of(raw, entry, key),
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
            # The image's own copy of the tools' source (story 891). The check reads
            # no image, so it cannot know what one holds: a mind with nothing laid
            # over the place the copy would sit is named, as holding it when its
            # build is from a git address, as not known otherwise.
            if not _image_copy_hidden(service):
                try:
                    git_context = _git_build_context(service, env)
                    unknown = None
                except Unresolved as exc:
                    git_context, unknown = None, f"its image is built from a context this check cannot work out ({exc})"
                if git_context:
                    add(findings, "image", git_context,
                        f"is built from {git_context}, so its image holds a copy of the Hive Tools "
                        f"source at {IMAGE_TOOLS_PATH} and nothing hides it: lay an empty mount "
                        f"there (`hide-tools --write` adds `{IMAGE_TOOLS_PATH}:{MASK}`)")
                else:
                    add(findings, "image", "build" if service.get("build") else "image",
                        f"{unknown or _how_built(service)}; this check cannot tell whether that image "
                        f"holds a copy of the Hive Tools source at {IMAGE_TOOLS_PATH}; {_what_is_known(service, bool(unknown))}, "
                        f"and nothing hides it: lay an empty "
                        f"mount there (`hide-tools --write` adds `{IMAGE_TOOLS_PATH}:{MASK}`)")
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
            # The mounts rule (story 939): a mind without the operator role keeps
            # write access to the checkout and the dev folder to do its work, but
            # may not be able to write anything an operator runs or trusts. For
            # every writable mount that reaches such a path, a read-only mount of
            # that path must lie over it; otherwise the path is named.
            for source, target, text, writable, is_host in _volume_entries(service):
                if not is_host and writable:
                    named_writers.setdefault(source, []).append(name)
            entries = _host_entries(service, path, env, maps)
            if any(wr and _within(str(root), w) for _r, w, _t, _x, wr in entries):
                override_reachers.append(name)
            if live is not None:
                container = service.get("container_name") or f"hive-mind-{name}"
                gaps = top_names_in_mind(root, entries, str(container), live)
                if gaps is None:
                    not_running.append(name)
                    add(findings, "mount", str(container),
                        f"was not judged: no running container named {container} was found, so "
                        "its mounts could not be read; start it, or if its container has another "
                        "name this check cannot find it; it is not called clean")
                for gap in gaps or []:
                    add(findings, "mount", gap["name"],
                        f"has no read-only mount at {gap['seen']} in the running container: "
                        + "it was never laid or has dropped (a file deleted or replaced on the host "
                        "removes it without a word): lay it with `protect --write`, then recreate the mind")
            for hit in uncovered(root, name, entries, masks, operator_folders):
                if "ancestor" in hit:
                    add(findings, "mount", hit["text"],
                        f"is writable and {hit['ancestor']} above {hit['protected']} is not a mount "
                        f"of its own at {hit['ancestor_seen']}: the mind could rename that folder "
                        "and put its own file where the protected one was (an operator runs or "
                        "trusts it: " + hit["why"] + "); give that folder its own mount")
                    continue
                add(findings, "mount", hit["text"],
                    f"is writable and reaches {hit['protected']}, which an operator runs or trusts "
                    f"({hit['why']}): "
                    + ("this mount is inside it and must be read-only" if hit["seen"] is None
                       else "lay a read-only mount of it over this one"))
            for key in _PRIVILEGE_KEYS:
                if service.get(key):
                    add(findings, "privilege", key,
                        f"sets {key}: only an operator mind may run with the host's power")
            for key in _HOST_NAMESPACE_KEYS:
                if str(service.get(key) or "").lower() == "host":
                    add(findings, "privilege", key,
                        f"shares the host's {key}: only an operator mind may")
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
    # A plain `docker compose up` reads docker-compose.override.yml, and a mind that
    # can write the checkout could create it. It must be there, laid over read-only.
    if checked and (root / "docker-compose.yml").is_file() \
            and not (root / "docker-compose.override.yml").exists() and override_reachers:
        findings.append({"mind": ", ".join(sorted(set(override_reachers))), "file": "", "line": None,
                         "entry": "docker-compose.override.yml", "kind": "mount",
                         "reasons": ["there is no docker-compose.override.yml beside the stack file, "
                                     "so a mind that writes the checkout could create one that a plain "
                                     "`docker compose up` reads: run `protect --write`, which makes an "
                                     "empty one and lays it over read-only"]})
    if live is not None:
        for gap in top_names_on_host(root, live):
            findings.append({"mind": "host", "file": str(root / gap["name"]), "line": None,
                             "entry": gap["name"], "kind": "mount", "reasons": [gap["reason"]]})
    # A named volume more than one ordinary mind can write is a place one mind can
    # change what another runs (the shared codex install).
    for volume, minds in sorted(named_writers.items()):
        if len(set(minds)) > 1:
            findings.append({"mind": ", ".join(sorted(set(minds))), "file": "", "line": None,
                             "entry": volume, "kind": "mount",
                             "reasons": [f"the volume {volume} is writable by {len(set(minds))} "
                                         "minds without the operator role: one can change what "
                                         "another runs; mount it read-only"]})
    if not checked and not skipped:
        raise Stop(f"found no mind container file to check under {root}: wrong --root?")
    return {"ok": not findings, "root": str(root), "checked": sorted(set(checked)),
            "operators": sorted(set(skipped)), "findings": findings, "pending": pending,
            **({"not_running": sorted(set(not_running))} if live is not None else {})}


#: Where the Hive Tools source sits inside every mind's image when the image
#: carries a copy of the published tree (the Dockerfile's WORKDIR is
#: /usr/src/app and the tree is copied there).
IMAGE_TOOLS_PATH = "/usr/src/app/modules/hive-tools"

_GIT_CONTEXT = re.compile(r"^(?:[a-z][a-z0-9+.-]*://|git@|github\.com/)", re.I)


def _git_build_context(service: dict, env: dict[str, str]) -> str | None:
    """The git address a mind's image is built from, or None when it is built
    from a folder or not built here. Docker skips the ignore file that leaves
    `modules/` out for a build from a git address, so the whole tree, the tools'
    source included, is copied into the image. Raises Unresolved when the
    context names a variable that has no value."""
    build = service.get("build")
    context = build.get("context") if isinstance(build, dict) else build
    if not isinstance(context, str) or not context.strip():
        return None
    context = expand(context.strip(), env)
    return context if _GIT_CONTEXT.match(context) else None


def _how_built(service: dict) -> str:
    if service.get("build"):
        return "its image is built from a folder on this host"
    return "its container file names a ready-made image and no build"


def _what_is_known(service: dict, unresolved: bool = False) -> str:
    """The one thing this check can say of an image it cannot read, by how it is made."""
    if unresolved:
        return "whether it does depends on where that context points"
    if service.get("build"):
        return ("the ignore file of a folder build leaves `modules/` out, so it holds one only "
                "if that file has been changed or the image was built another way")
    return "whether it does depends on how that image was built, which this check cannot see"


def _image_copy_hidden(service: dict) -> bool:
    """Whether something laid over the image's copy of the tools' source hides it:
    a tmpfs or a file on it or above it, or any mount at a folder above it."""
    places = _tmpfs(service) + [os.path.normpath(t) for _s, t, _x in _volumes(service) if t]
    return any(_within(IMAGE_TOOLS_PATH, place) for place in places)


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
    pending: list[tuple[Path, str]] = []    # written only once every file has read back
    stops: list[str] = []                   # a file that cannot be edited: told after every file is read
    for path in compose_files:
        try:
            with open(path, encoding="utf-8", newline="") as handle:
                raw = handle.read()
            found_services = _mind_services(path, known)
        except (OSError, UnicodeDecodeError, Stop) as exc:
            stops.append(str(exc) if isinstance(exc, Stop) else f"cannot read {path}: {exc}")
            continue
        added: dict[str, list[str]] = {}
        for key, service, _ in found_services:
            masks = _tmpfs(service) + [os.path.normpath(t) for s_, t, _ in _volumes(service)
                                       if os.path.normpath(s_) == "/dev/null" and t]
            # No image can be read here, so every mind with nothing over the image's
            # copy of the tools' source gets the empty mount, however it is built.
            if not _image_copy_hidden(service):
                added.setdefault(key, []).append(f"{IMAGE_TOOLS_PATH}:{MASK}")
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
                                        "problem": "mounts the tools' source itself or a folder in it, so "
                                                   "this mind can still see the tools' source until "
                                                   "this mount is removed: remove this mount"})
                    elif _within(tools, where):
                        seen = os.path.normpath(os.path.join(
                            target, os.path.relpath(tools, where)))
                        if any(_within(seen, m) and _within(m, os.path.normpath(target))
                               for m in masks):
                            continue
                        entry = f"{seen}:{MASK}"
                        if entry not in added.setdefault(key, []):
                            added[key].append(entry)
        if added:
            # Dry run or not, the edit is made and read back, so a file this step
            # cannot edit is reported before anyone runs it with `write`.
            if "\r" in raw.replace("\r\n", ""):
                stops.append(f"{path}: it has a line ending of a lone carriage return, which this step "
                             "does not edit; save the file with plain or Windows line endings, or add "
                             "the empty mounts by hand: "
                             + "; ".join(f"{k}: {', '.join(v)}" for k, v in added.items()))
                continue
            bom = "\ufeff" if raw.startswith("\ufeff") else ""
            body = raw[len(bom):]
            try:
                text = _add_tmpfs(body, added)
                _read_back(path, body, text, added)
            except Stop as exc:
                stops.append(str(exc) if str(exc).startswith(str(path)) else f"{path}: {exc}")
                continue
            pending.append((path, bom + text))
        for key, entries in added.items():
            changes.append({"mind": key, "file": str(path), "add": entries, "written": False})
    if stops:
        # Whatever stops the run, every problem found in every file is still told.
        raise StopWithReport(
            "; ".join(stops) + ("; nothing was written to any file" if write
                                else "; nothing was written (a dry run), and a run with the write "
                                     "option would stop here too"),
            {"changes": changes})
    if write:
        done: list[str] = []
        for path, text in pending:
            try:
                with open(path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(text)
            except OSError as exc:
                for c in changes:
                    c["written"] = "add" in c and c["file"] in done
                raise StopWithReport(f"cannot write {path}: {exc}; written before it: "
                                     f"{', '.join(done) or 'nothing'}", {"changes": changes}) from exc
            done.append(str(path))
        for c in changes:
            c["written"] = "add" in c
    return {"ok": not any("problem" in c for c in changes), "changes": changes}


class StopWithReport(Stop):
    """A stop that still carries what the run found, so a person reads every problem."""

    def __init__(self, message: str, report: dict) -> None:
        super().__init__(message)
        self.report = report


class _StrictLoader(yaml.SafeLoader):
    """Reads YAML like the safe loader but refuses a mapping that has a key twice,
    which Compose refuses and the plain loader quietly lets the last one win."""


def _construct_without_duplicates(loader: yaml.SafeLoader, node: yaml.MappingNode,
                                  deep: bool = False) -> dict:
    seen: set = set()
    for key_node, _ in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"the key {key!r} is there twice", key_node.start_mark)
        seen.add(key)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_StrictLoader.construct_mapping = _construct_without_duplicates


def _read_back(path: Path, before: str, after: str, added: dict[str, list[str]]) -> None:
    """Read the text about to be written as Compose would and stop, writing
    nothing, unless it parses, has no key twice, still has everything it had, and
    gives each mind a `tmpfs` list holding what was to be added."""
    def fail(why: str) -> Stop:
        return Stop(f"{path}: the change would leave a file that is not right ({why}); "
                    f"nothing was written, add the empty mounts by hand: "
                    + "; ".join(f"{k}: {', '.join(v)}" for k, v in added.items()))
    try:
        old = yaml.safe_load(before) or {}
        new = yaml.load(after, Loader=_StrictLoader) or {}
    except yaml.YAMLError as exc:
        raise fail(f"it does not read: {_yaml_words(exc)}") from exc
    if not isinstance(new, dict) or not isinstance(new.get("services"), dict):
        raise fail("it has no services section")
    if {k: v for k, v in new.items() if k != "services"} != {
            k: v for k, v in old.items() if k != "services"}:
        raise fail("something outside the services changed")
    for name, was in (old.get("services") or {}).items():
        now = new["services"].get(name)
        if name not in added:
            if now != was:
                raise fail(f"{name} changed and was not to")
            continue
        if not isinstance(now, dict):
            raise fail(f"{name} is gone")
        rest = lambda d: {k: v for k, v in d.items() if k != "tmpfs"}
        if rest(now) != rest(was):
            raise fail(f"{name} changed beyond its tmpfs list")
        had = was.get("tmpfs") or []
        if now.get("tmpfs") != [*had, *added[name]]:
            raise fail(f"{name} does not hold the tmpfs list that was meant")
    if set(new["services"]) != set((old.get("services") or {})):
        raise fail("the set of services changed")


def _add_tmpfs(raw: str, added: dict[str, list[str]]) -> str:
    """The file with each entry added to its service's `tmpfs` list, or a new
    `tmpfs` list put after its `volumes` list. Every other line is untouched."""
    lines = re.findall(r"[^\n]*\n|[^\n]+", raw)

    def eol(at: int) -> str:
        """The line ending of the line at `at`, else of the nearest line above that has one."""
        for i in range(min(at, len(lines) - 1), -1, -1):
            if lines[i].endswith("\r\n"):
                return "\r\n"
            if lines[i].endswith("\n"):
                return "\n"
        return "\r\n" if "\r\n" in raw else "\n"

    def close(at: int) -> str:
        """Give the line at `at` an ending if it has none (the file's last line); return the ending to use below it."""
        if not lines[at].endswith("\n"):
            lines[at] += eol(at - 1)
        return eol(at)
    for service, entries in added.items():
        s_at = _service_line(lines, service)
        s_indent = len(lines[s_at]) - len(lines[s_at].lstrip())
        end = len(lines)
        for i in range(s_at + 1, len(lines)):
            if lines[i].strip() and not lines[i].lstrip().startswith("#") \
                    and len(lines[i]) - len(lines[i].lstrip()) <= s_indent:
                end = i
                break
        # The service's own keys sit at the indent of its first line; a `tmpfs:` or
        # `volumes:` deeper down belongs to a volume entry or another block.
        own = next((len(l) - len(l.lstrip()) for l in lines[s_at + 1:end]
                    if l.strip() and not l.lstrip().startswith("#")), s_indent + 2)

        def find(key: str) -> tuple[int, int, str] | None:
            for i in range(s_at + 1, end):
                if re.fullmatch(rf"\s*{key}:\s*(#.*)?", lines[i].rstrip("\r\n")) \
                        and len(lines[i]) - len(lines[i].lstrip()) == own:
                    k_indent = own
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
            nl = close(stop - 1) if stop else eol(stop)
            lines[stop:stop] = [f"{item}- {e}{nl}" for e in entries]
            continue
        # A `tmpfs:` written in any form this editor does not read (`tmpfs: []`, a
        # single string) would be a second key: say so rather than write a broken file.
        if any(re.match(r"\s*tmpfs\s*:\s*\S", lines[i]) and
               len(lines[i]) - len(lines[i].lstrip()) == own for i in range(s_at + 1, end)):
            raise Stop(f"{service} has a tmpfs written in a form this step does not edit; "
                       f"add `{entries[0]}` to it by hand")
        vols = find("volumes")
        if vols is None:
            # Neither list: a new `tmpfs` list after the service's last line.
            last = max((i for i in range(s_at + 1, end) if lines[i].strip()), default=s_at)
            nl = close(last)
            key_indent = next((l[: len(l) - len(l.lstrip())] for l in lines[s_at + 1:end]
                               if l.strip() and not l.lstrip().startswith("#")),
                              " " * (s_indent + 2))
            lines[last + 1:last + 1] = [f"{key_indent}tmpfs:{nl}"] + [
                f"{key_indent}  - {e}{nl}" for e in entries]
            continue
        v_at, stop, item = vols
        k_indent = " " * (len(lines[v_at]) - len(lines[v_at].lstrip()))
        nl = close(stop - 1) if stop else eol(stop)
        lines[stop:stop] = [f"{k_indent}tmpfs:{nl}"] + [f"{item}- {e}{nl}" for e in entries]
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


def _service_line(lines: list[str], service: str) -> int:
    """The line of the service's own key: of the lines in the top-level
    `services` block that name it (a volume or network of the same name is not
    one), the one that sits shallowest, since a `depends_on` or `links` entry naming the same
    mind sits deeper than the service does."""
    top = next((i for i, l in enumerate(lines)
                if re.fullmatch(r"""["']?services["']?:\s*(&\S+\s*)?(#.*)?""", l.rstrip("\r\n"))), None)
    if top is None:
        raise Stop("cannot find a `services:` line on its own to edit (the services are written "
                   "another way, such as in braces); add the empty mounts by hand")
    stop = next((i for i in range(top + 1, len(lines))
                 if lines[i].strip() and not lines[i].lstrip().startswith("#")
                 and not lines[i][0].isspace() and not lines[i].startswith("- ")),
                len(lines))
    found = [(len(l) - len(l.lstrip()), i) for i, l in enumerate(lines)
             if top < i < stop and re.fullmatch(rf"""\s+["']?{re.escape(service)}["']?:\s*(#.*)?""", l.rstrip("\r\n"))]
    if not found:
        raise Stop(f"cannot find the service {service} to edit: its line is not `{service}:` "
                   f"alone under a top-level `services:`; add its empty mount by hand")
    return min(found)[1]


def _service_range(lines: list[str], service: str) -> tuple[int, int]:
    start = _service_line(lines, service)
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].strip() and not lines[i].lstrip().startswith("#") \
                and len(lines[i]) - len(lines[i].lstrip()) <= indent:
            end = i
            break
    return start, end


def _list_range(lines: list[str], start: int, end: int, key: str) -> tuple[int, int, str] | None:
    """(first line of the entries, line after the last entry, entry indent)."""
    for i in range(start + 1, end):
        if re.fullmatch(rf"\s*{key}:\s*", lines[i].rstrip("\n")):
            k = len(lines[i]) - len(lines[i].lstrip())
            stop, item = i + 1, " " * (k + 2)
            for j in range(i + 1, end):
                if not lines[j].strip() or lines[j].lstrip().startswith("#"):
                    continue
                ind = len(lines[j]) - len(lines[j].lstrip())
                if ind < k or (ind == k and not lines[j].lstrip().startswith("-")):
                    break
                if lines[j].lstrip().startswith("-"):
                    item = lines[j][:ind]
                stop = j + 1
            return i + 1, stop, item
    return None


def _overlay_entry(protected: str, root: Path, env: dict[str, str]) -> str | None:
    """The read-only volume line that lays `protected` over a writable mount, spelt
    the way the container files spell host paths (${HOST_PROJECT_DIR:-.} for the
    checkout, ${HOST_DEV_DIR} for the dev folder); None when it is under neither."""
    p = os.path.normpath(protected)
    if _within(p, str(root)):
        rel = os.path.relpath(p, str(root))
        return f"${{HOST_PROJECT_DIR:-.}}/{rel}:/usr/src/app/{rel}:ro"
    if _within(p, str(root.parent)):
        rel = os.path.relpath(p, str(root.parent))
        return f"${{HOST_DEV_DIR}}/{rel}:/mnt/dev/{rel}:ro"
    return None


def _host_entries(service: dict, path: Path, env: dict[str, str],
                  maps: list[tuple[str, str]]) -> list[tuple[str, str, str, str, bool]]:
    """(source as written, where it is on the host, container path, text, writable)
    of every host mount of a service that can be placed."""
    out = []
    for source, target, text, writable, is_host in _volume_entries(service):
        if not is_host or source == "/dev/null":
            continue
        try:
            out.append((source, _norm(expand(source, env), path.parent, maps),
                        os.path.normpath(target), text, writable))
        except Unresolved:
            continue
    return out


def _masks(service: dict) -> list[str]:
    return _tmpfs(service) + [os.path.normpath(t) for s_, t, _ in _volumes(service)
                              if os.path.normpath(s_) == "/dev/null" and t]


def protect(root: Path, compose_files: list[Path], env_file: Path | None,
            operator_set: set[str], maps: list[tuple[str, str]] = (),
            write: bool = False) -> dict[str, Any]:
    """For every mind without the operator role, the read-only mounts that lay what an operator runs
    over its writable checkout and dev folder, and with `write` put them in. Only
    entries are added: nothing already there is changed or removed, no folder is
    moved, a path that is not there is not mounted (Docker would create it,
    root-owned), and a result that does not parse is never written. A writable
    mount that is inside something an operator runs cannot be fixed by an overlay:
    it is a `problem`, left exactly as it is."""
    env = {**_env_file(env_file or root / ".env"), **os.environ}
    maps = [*maps]
    if env.get("HOST_PROJECT_DIR"):
        maps.append((os.path.normpath(env["HOST_PROJECT_DIR"]), str(root)))
    if env.get("HOST_DEV_DIR"):
        maps.append((os.path.normpath(env["HOST_DEV_DIR"]), str(root.parent)))
    minds_dir = root / "minds"
    known = ({p.name.lower() for p in minds_dir.iterdir() if p.is_dir()}
             if minds_dir.is_dir() else set())
    operator_folders = [p.name for p in sorted(minds_dir.iterdir())
                        if p.is_dir() and p.name not in _NOT_MINDS
                        and (p.name in operator_set or p.name.lower() in operator_set
                             or _mind_id({}, env, root, p.name) in operator_set)] \
        if minds_dir.is_dir() else []
    # hide-tools first: laid over a mind that still reaches the tools' source, the
    # overlays would look finished while the source is still in reach.
    secrets = Secrets(root, root / "keys", [])
    for path in compose_files:
        for key, service, _ in _mind_services(path, known):
            name = _mind_name(service, env, key)
            if _mind_id(service, env, root, name) in operator_set or name in operator_set:
                continue
            masks = _masks(service)
            for source, target, text in _volumes(service):
                try:
                    where = _norm(expand(source, env), path.parent, maps)
                except Unresolved:
                    continue
                if secrets.tools_reasons(where, target, masks):
                    raise Stop(f"{name} ({path}) still reaches the Hive Tools source ({text}): "
                               "run hide-tools --write first, then protect; nothing was changed")
    changes: list[dict] = []
    override = root / "docker-compose.override.yml"
    made_override = False
    if write and (root / "docker-compose.yml").is_file() and not override.exists():
        override.write_text("services: {}\n")
        made_override = True
    for path in compose_files:
        lines = path.read_text().splitlines(keepends=True)
        touched = False
        for key, service, _ in _mind_services(path, known):
            name = _mind_name(service, env, key)
            if _mind_id(service, env, root, name) in operator_set or name in operator_set:
                continue
            entries = _host_entries(service, path, env, maps)
            masks = _masks(service)
            volumes_to_add: list[str] = []
            masks_to_add: list[str] = []
            problems: list[dict] = []
            for hit in uncovered(root, name, entries, masks, operator_folders):
                if "ancestor" in hit:
                    rel = os.path.relpath(hit["ancestor"], hit["where"])
                    entry = f"{hit['raw'].rstrip('/')}/{rel}:{hit['ancestor_seen']}:rw"
                    if entry not in volumes_to_add:
                        volumes_to_add.append(entry)
                elif hit["seen"] is None:
                    problems.append({"entry": hit["text"], "problem":
                                     f"is writable inside {hit['protected']}: it must be read-only; not changed"})
                else:
                    rel = os.path.relpath(hit["protected"], hit["where"])
                    src = hit["raw"].rstrip("/") + ("" if rel == "." else "/" + rel)
                    entry = f"{src}:{hit['seen']}:ro"
                    if entry not in volumes_to_add:
                        volumes_to_add.append(entry)
            if not (volumes_to_add or masks_to_add or problems):
                continue
            for list_key, wanted in (("tmpfs", masks_to_add), ("volumes", volumes_to_add)):
                if not wanted:
                    continue
                s_at, s_end = _service_range(lines, key)
                found = _list_range(lines, s_at, s_end, list_key)
                if found is None:
                    problems.append({"entry": key, "problem":
                                     f"has no {list_key} list to add to; not changed"})
                    continue
                _first, stop, item = found
                lines[stop:stop] = [f"{item}- {e}\n" for e in wanted]
                touched = True
            changes.append({"mind": name, "file": str(path),
                            "added": volumes_to_add + masks_to_add, "problems": problems,
                            "written": False})
        if touched and write:
            text = "".join(lines)
            try:
                yaml.safe_load(text)
            except yaml.YAMLError as exc:
                raise Stop(f"the change to {path} would leave it unreadable: {exc}") from exc
            path.write_text(text)
            for c in changes:
                if c["file"] == str(path) and c["added"]:
                    c["written"] = True
    # A name that is not there is not mounted (Docker would make it, root-owned), so
    # nothing was laid for it: say so, and do not end clean. (The override beside a
    # stack file is made above, or named by `check`, so it is not repeated here.)
    missing = [n for n in TOP_COMPOSE_NAMES if not os.path.lexists(root / n)
               and not (n == "docker-compose.override.yml" and (root / "docker-compose.yml").is_file())]
    for n in missing:
        changes.append({"mind": "host", "file": str(root / n), "added": [], "written": False,
                        "problems": [{"entry": n, "problem":
                                      f"{root / n} is missing, so nothing was laid for it: root makes "
                                      "the file and sets the immutable flag by hand (the steps are in "
                                      "docs/setup/one-repository.md, under 'The five top-folder files'), "
                                      "then run protect again"}]})
    return {"ok": not any(c["problems"] for c in changes), "changes": changes,
            "override_file_made": made_override}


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
    c.add_argument("--live", action="store_true",
                   help="also look at the running minds' mounts and at the five files on this host "
                        "(run on the host, as a user who can read /proc and use docker)")
    r = sub.add_parser("protect", help="lay what an operator runs over every ordinary mind's "
                       "writable checkout and dev folder (a dry run unless --write)")
    r.add_argument("--root", default=str(Path(__file__).resolve().parents[3]))
    r.add_argument("--compose", action="append", default=[])
    r.add_argument("--env-file")
    r.add_argument("--operators")
    r.add_argument("--map", action="append", default=[], metavar="HOST=LOCAL")
    r.add_argument("--write", action="store_true", help="really edit the files")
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
    if args.command == "protect":
        try:
            root = Path(os.path.realpath(args.root))
            files = [Path(f) for f in args.compose] or _default_compose(root)
            report = protect(root, files, Path(args.env_file) if args.env_file else None,
                                    operators(args.operators),
                                    [tuple(m.split("=", 1)) for m in args.map], write=args.write)
        except Stop as exc:
            print(json.dumps({"error": str(exc), "kind": "Stop"}))
            return 2
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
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
            print(json.dumps({"error": str(exc), "kind": "Stop",
                              **getattr(exc, "report", {})}, indent=2))
            return 2
        print(json.dumps(report, indent=2))
        return 0 if report["ok"] else 1
    try:
        root = Path(os.path.realpath(args.root))
        files = [Path(f) for f in args.compose] or _default_compose(root)
        report = check(root, files, Path(args.env_file) if args.env_file else None,
                       Path(args.key_root) if args.key_root else None,
                       args.secret, operators(args.operators),
                       [tuple(m.split("=", 1)) for m in args.map],
                       Live() if args.live else None)
        if args.strict_pending and report["pending"]:
            report["ok"] = False
    except Stop as exc:
        print(json.dumps({"error": str(exc), "kind": "Stop"}))
        return 2
    print(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
