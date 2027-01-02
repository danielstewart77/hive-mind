"""The project folders a containerised Mind can reach.

A Mind's bind mounts live in its own compose fragment
(`minds/<name>/container/compose.yaml`), which is the durable truth: a
`docker restart` replays the config the container was created with and
genuinely cannot add a mount, so a change here is written to the fragment and
the container is then recreated from it.

Two kinds of mount appear in that fragment and only one is editable from
here. A *project* mount is one this control wrote: its source is a declared
root's compose variable and its destination is under that root's container
path. Everything else is infrastructure — the checkout the Mind boots from,
its keyring, its harness — shown so the operator can see it and never
rewritten, because a Mind that lost one of those does not start.

Nothing outside the declared roots can be mounted however the request is
spelled. Containment is judged on the *resolved* path: a `..` and a symlink
aimed out of the root both land outside it, and this is a bind mount on the
host, so what the kernel would mount is what decides.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import posixpath
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

import configuration_data

#: A folder name the operator may create. Deliberately narrower than what the
#: filesystem allows: this name becomes a path inside a compose file, and a
#: colon or a `$` in it would be read by the compose parser rather than by us.
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,127}$")

_MIND_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")

#: `${VAR}` or `${VAR:-default}`, optionally followed by a path under it.
_SOURCE_RE = re.compile(
    r"^\$\{(?P<var>[A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}(?P<rel>/.+)?$"
)

#: The roots a Mind's mounts may come from, seeded with Daniel's Dev tree.
#: Overridable as JSON in `MIND_MOUNT_ROOTS` so a second root can be added
#: without a code change — each root names the compose variable its spec is
#: written with, the path *this console* can see it at, and the directory
#: inside the Mind its folders appear under.
_DEFAULT_ROOTS: list[dict[str, str]] = [
    {
        "key": "dev",
        "label": "Dev",
        "compose_var": "HOST_DEV_DIR",
        "console_path": "/dev_roots",
        "container_root": "/mnt/dev",
    }
]


@dataclass(frozen=True)
class MountRoot:
    key: str
    label: str
    compose_var: str
    console_path: Path
    container_root: str

    def as_json(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "container_root": self.container_root,
            "readable": self.console_path.is_dir(),
        }


def declared_roots() -> list[MountRoot]:
    raw = os.getenv("MIND_MOUNT_ROOTS", "").strip()
    entries = _DEFAULT_ROOTS
    if raw:
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"MIND_MOUNT_ROOTS is not valid JSON: {exc}") from exc
        if not isinstance(parsed, list) or not all(isinstance(e, dict) for e in parsed):
            raise ValueError("MIND_MOUNT_ROOTS must be a list of objects")
        entries = parsed
    roots: list[MountRoot] = []
    for entry in entries:
        # Every field is named, including `container_root`: defaulting it
        # would silently mount a second root over Dev's own path inside every
        # Mind, and a typo in one field must refuse the configuration rather
        # than raise past the routes as a 500 that reads like a Mind which is
        # not a container.
        missing = [
            field
            for field in ("key", "compose_var", "console_path", "container_root")
            if not str(entry.get(field) or "").strip()
        ]
        if missing:
            raise ValueError(
                "MIND_MOUNT_ROOTS is missing " + ", ".join(missing) + " on a root"
            )
        roots.append(
            MountRoot(
                key=str(entry["key"]),
                label=str(entry.get("label") or entry["key"]),
                compose_var=str(entry["compose_var"]),
                console_path=Path(str(entry["console_path"])),
                container_root=str(entry["container_root"]).rstrip("/"),
            )
        )
    if len({root.key for root in roots}) != len(roots):
        raise ValueError("MIND_MOUNT_ROOTS names one key twice")
    return roots


def _root(key: str) -> MountRoot:
    for root in declared_roots():
        if root.key == key:
            return root
    raise ValueError(f"{key} is not a declared mount root")


def _root_for_var(var: str) -> MountRoot | None:
    for root in declared_roots():
        if root.compose_var == var:
            return root
    return None


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------


def resolve_folder(root: MountRoot, relative: str) -> str:
    """The folder a request names, as a path relative to its root.

    Refuses anything that does not resolve *inside* the root — a `..`, an
    absolute path, a symlink pointing out of it. The check is on the resolved
    path because that is what the kernel would bind.
    """
    relative = (relative or "").strip()
    base = root.console_path.resolve()
    if not base.is_dir():
        raise ValueError(f"{root.label} is not readable from the console")
    # Judged before the separators are trimmed. Stripping first turns `/etc`
    # into `etc`, which is then resolved under the root and accepted whenever
    # a folder of that name happens to exist there — an absolute path quietly
    # answered with a different folder.
    if relative.startswith(("/", "\\")) or Path(relative).is_absolute():
        raise ValueError("A folder is named relative to its root")
    relative = relative.strip("/")
    if relative in {"", "."}:
        return ""
    # A name this control cannot write is refused on the way in, not just on
    # the way out of `create_folder`. A folder holding a `$` would be read by
    # the compose parser as a variable and mounted from somewhere else
    # entirely, while the panel went on showing the name that was picked.
    for segment in relative.split("/"):
        if not _SEGMENT_RE.fullmatch(segment):
            raise ValueError(
                f"{segment} is not a name this control can write into a compose file"
            )
    target = (base / relative).resolve()
    if target != base and base not in target.parents:
        raise ValueError(f"{relative} is outside {root.label}")
    if not target.is_dir():
        raise ValueError(f"{relative} is not a folder")
    return target.relative_to(base).as_posix()


def folder_exists(root: MountRoot, relative: str) -> bool:
    """Whether a folder a fragment already names is still there.

    A folder removed on the host leaves a mount declared for a path that no
    longer exists; the page says so rather than offering a row whose every
    save is refused for a reason nothing on screen explains.
    """
    try:
        resolve_folder(root, relative)
    except ValueError:
        return False
    return True


def list_folders(root_key: str, relative: str = "") -> dict[str, Any]:
    """The folders directly under one place in a declared root."""
    root = _root(root_key)
    resolved = resolve_folder(root, relative)
    base = root.console_path.resolve()
    here = base / resolved if resolved else base
    folders = []
    for child in sorted(here.iterdir(), key=lambda p: p.name.lower()):
        if not child.is_dir():
            continue
        try:
            path = resolve_folder(root, f"{resolved}/{child.name}" if resolved else child.name)
        except ValueError:
            # A symlink out of the root: named rather than dropped, so the
            # page can say why it is not offered.
            folders.append({"name": child.name, "path": "", "mountable": False})
            continue
        folders.append({"name": child.name, "path": path, "mountable": True})
    return {"root": root.key, "path": resolved, "folders": folders}


def create_folder(root_key: str, parent: str, name: str) -> dict[str, Any]:
    """Create one folder under a declared root, and nowhere else."""
    root = _root(root_key)
    name = (name or "").strip()
    if not _SEGMENT_RE.fullmatch(name):
        raise ValueError(
            "A folder name may hold letters, digits, spaces, dots, dashes and underscores"
        )
    resolved_parent = resolve_folder(root, parent)
    base = root.console_path.resolve()
    target = (base / resolved_parent / name) if resolved_parent else (base / name)
    try:
        target.mkdir()
    except FileExistsError as exc:
        # Reporting a creation that did not happen would also chown a folder
        # this control never made. It is already in the list to be added.
        raise ValueError(f"{name} already exists here — add it instead") from exc
    # Judged after the fact as well: the parent resolving inside the root is
    # not on its own a promise about the child.
    path = resolve_folder(root, f"{resolved_parent}/{name}" if resolved_parent else name)
    # This console runs as root. A folder it creates and the Mind then writes
    # into would otherwise be root-owned on the operator's own machine.
    try:
        os.chown(
            target,
            int(os.getenv("HOST_UID", "1000")),
            int(os.getenv("HOST_GID", "1000")),
        )
    except (OSError, ValueError):
        pass
    return {"root": root.key, "path": path, "name": name}


# ---------------------------------------------------------------------------
# The fragment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComposeTarget:
    """Where a Mind's mounts are written, and what recreates it from them."""

    fragment: Path
    project_path: str
    service: str
    env_file: Path


def hive_mind_project_path() -> str:
    """Where the hive_mind checkout is on the host, as hive-tools names it.

    Configured, or derived from the host's Dev root this console already
    mounts. Never a person's home written in here (story 2.1.19): the
    console belongs to every user of this hive, and a default naming one of
    them is wrong on every install but his.
    """
    configured = os.getenv("HIVE_MIND_PROJECT_PATH", "").strip()
    if configured:
        return configured
    root = os.getenv("HOST_DEV_DIR", "").strip()
    if not root:
        raise ValueError(
            "neither HIVE_MIND_PROJECT_PATH nor HOST_DEV_DIR is set, so the "
            "console cannot say where the hive_mind checkout is")
    return os.path.join(root, "hive_mind")


def compose_target(name: str) -> ComposeTarget:
    """This Mind's compose file, as this console can reach it.

    A Mind in the hive's own stack keeps a fragment under hive_mind's
    `minds/`, recreated by that project. A containerised edge Mind has its own
    compose project in its own checkout, so it is named in
    `MIND_COMPOSE_TARGETS` rather than assumed — the alternative is a control
    that writes nothing and a recreate aimed at a service the named project
    does not contain.
    """
    if not _MIND_NAME_RE.fullmatch(name or ""):
        raise ValueError("Invalid Mind name")
    raw = os.getenv("MIND_COMPOSE_TARGETS", "").strip()
    if raw:
        try:
            targets = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"MIND_COMPOSE_TARGETS is not valid JSON: {exc}") from exc
        if not isinstance(targets, dict):
            raise ValueError("MIND_COMPOSE_TARGETS must be an object keyed by Mind name")
        entry = targets.get(name)
        if isinstance(entry, dict):
            missing = [
                field
                for field in ("fragment", "project_path")
                if not str(entry.get(field) or "").strip()
            ]
            if missing:
                raise ValueError(
                    f"MIND_COMPOSE_TARGETS is missing {', '.join(missing)} for {name}"
                )
            return ComposeTarget(
                fragment=Path(str(entry["fragment"])),
                project_path=str(entry["project_path"]),
                service=str(entry.get("service") or name),
                env_file=Path(str(entry.get("env_file") or "/env_hive_mind/.env")),
            )
    return ComposeTarget(
        fragment=configuration_data.HIVE_MIND_MINDS_CONFIG_DIR
        / name
        / "container"
        / "compose.yaml",
        project_path=hive_mind_project_path(),
        service=name,
        env_file=Path("/env_hive_mind/.env"),
    )


def fragment_path(name: str) -> Path:
    return compose_target(name).fragment


def compose_variables(env_file: Path) -> set[str] | None:
    """The variable names that compose file's project defines.

    None when the file cannot be read, which is not the same as a file that
    defines nothing: an undefined variable in a bind source expands to the
    empty string, so `${HOST_NOTES_DIR}/journal` becomes `/journal` — created
    at the host filesystem root, root-owned and empty, while the panel goes on
    showing the folder that was picked.
    """
    try:
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    names = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if value.strip():
            names.add(key.strip())
    return names


def _spec_fields(spec: str) -> list[str]:
    """A bind spec's colon-separated fields.

    Split on the colons that separate the three fields, which is not every
    colon in the string: `${VAR:-default}` carries one of its own, and
    splitting naively there reports the tail of the source as the Mind's
    container path.
    """
    fields: list[str] = []
    current: list[str] = []
    depth = 0
    for char in str(spec):
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(0, depth - 1)
        if char == ":" and depth == 0:
            fields.append("".join(current))
            current = []
            continue
        current.append(char)
    fields.append("".join(current))
    return fields


def _split_spec(spec: str) -> tuple[str, str, str] | None:
    fields = _spec_fields(spec)
    if len(fields) < 2:
        return None
    return fields[0], fields[1], fields[2] if len(fields) > 2 else "rw"


def _project_row(spec: str) -> dict[str, Any] | None:
    """The row this control would show for a spec, or None if it owns none."""
    parts = _split_spec(spec)
    if not parts:
        return None
    source, target, mode = parts
    # Only the three-field spec with a plain mode is ours. A spec carrying a
    # SELinux label or a propagation flag (`ro,z`, `rw,rslave`) reads as
    # writable under a naive check and is flattened by a save that rewrites
    # three fields from a boolean — so it is left alone instead.
    if mode not in {"ro", "rw"} or len(_spec_fields(spec)) != 3:
        return None
    match = _SOURCE_RE.fullmatch(source)
    if not match:
        return None
    root = _root_for_var(match.group("var"))
    if root is None:
        return None
    relative = (match.group("rel") or "").strip("/")
    expected = f"{root.container_root}/{Path(relative).name}" if relative else root.container_root
    if target.rstrip("/") != expected:
        return None
    return {
        "root": root.key,
        "root_label": root.label,
        "path": relative,
        "name": Path(relative).name if relative else root.label,
        "container_path": expected,
        "writable": mode != "ro",
        "spec": spec,
    }


def mount_spec(root: MountRoot, relative: str, writable: bool) -> str:
    mode = "rw" if writable else "ro"
    if not relative:
        return f"${{{root.compose_var}}}:{root.container_root}:{mode}"
    return (
        f"${{{root.compose_var}}}/{relative}:"
        f"{root.container_root}/{Path(relative).name}:{mode}"
    )


class StaleFragment(Exception):
    """The fragment changed since the page that is saving read it."""


class NoComposeFile(Exception):
    """This Mind's container is not defined by a file this console can reach.

    Distinct from a file that cannot be read: nothing is wrong, the folders
    are simply not this console's to set — Mordecai holds the whole host
    filesystem through one mount declared in his own checkout's compose
    project. Reported as a control that does not apply rather than as an
    error to go and fix.
    """


def _service_volumes(document: Any, name: str) -> list[str]:
    services = document.get("services") if isinstance(document, dict) else None
    service = services.get(name) if isinstance(services, dict) else None
    if not isinstance(service, dict):
        raise ValueError(f"This fragment declares no service named {name}")
    volumes = service.get("volumes")
    if volumes is None:
        return []
    if not isinstance(volumes, list) or not all(isinstance(v, str) for v in volumes):
        raise ValueError(
            "This Mind's volumes are written in a form this control cannot "
            "rewrite (a long-syntax or merged list) — edit the fragment by hand"
        )
    return list(volumes)


def _entry_spec(line: str) -> str | None:
    """The bind spec a volumes-block line declares, or None if it is not one.

    A quoted spec is the same spec; an anchored or aliased entry is not one
    this control will rewrite, because the text on the line is not what the
    parsed document holds.
    """
    stripped = line.lstrip()
    if not stripped.startswith("-"):
        return None
    spec = stripped[1:].strip()
    if spec.startswith(("&", "*", "<<", "{", "[")):
        return None
    if len(spec) >= 2 and spec[0] == spec[-1] and spec[0] in {'"', "'"}:
        spec = spec[1:-1]
    return spec


def revision_of(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_mounts(name: str) -> dict[str, Any]:
    """The project folders this Mind's fragment declares, and what it may not edit."""
    target = compose_target(name)
    source = target.fragment
    if not source.is_file():
        raise NoComposeFile(
            "This Mind's container is not defined by a compose file this console "
            "can reach, so its folders are set where that file lives"
        )
    original = source.read_text(encoding="utf-8")
    document = yaml.safe_load(original)
    specs = _service_volumes(document, target.service)
    roots = declared_roots()
    by_key = {root.key: root for root in roots}
    mounts, infrastructure = [], []
    for spec in specs:
        row = _project_row(spec)
        if row is not None:
            root = by_key.get(row["root"])
            # A folder removed on the host is still declared here. Saying so is
            # the difference between a row the operator knows to drop and a
            # save refused for a reason nothing on screen explains.
            row["missing"] = not (root and folder_exists(root, row["path"]))
            mounts.append(row)
            continue
        parts = _split_spec(spec)
        infrastructure.append(
            {
                "spec": spec,
                "container_path": parts[1] if parts else spec,
                "writable": bool(parts) and parts[2] != "ro",
            }
        )
    rewritable, detail = True, ""
    try:
        _volume_block(original.splitlines(keepends=True), target.service)
    except ValueError as exc:
        # Found out now rather than when the operator presses Save: the panel
        # can list what is mounted and still say it cannot write this file.
        rewritable, detail = False, str(exc)
    return {
        "mounts": mounts,
        "infrastructure": infrastructure,
        "roots": [root.as_json() for root in roots],
        "revision": revision_of(original),
        "rewritable": rewritable,
        "detail": detail,
    }


def _volume_block(lines: list[str], name: str) -> tuple[int, int, str]:
    """The half-open line range of the service's volumes entries, and their indent."""
    found = _list_block(lines, name, "volumes")
    assert found is not None
    return found


def _list_block(lines: list[str], name: str, key: str) -> tuple[int, int, str] | None:
    """The half-open line range of one list under a service (``volumes`` or
    ``tmpfs``), and the indent of its entries. ``None`` for a ``tmpfs`` list the
    service does not have; a missing ``volumes`` list is an error."""
    services_at = None
    for index, line in enumerate(lines):
        if re.fullmatch(r"services:\s*", line.rstrip("\n")):
            services_at = index
            break
    service_at = None
    # Matched as a service key — a direct child of `services:`, at the indent
    # its siblings sit at. The same text appears as a top-level named volume
    # and as a `depends_on` entry inside another service, and taking the first
    # line anywhere that matches picks one of those instead.
    child_indent = None
    for index in range(0 if services_at is None else services_at + 1, len(lines)):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if services_at is not None:
            if child_indent is None:
                child_indent = indent
            if indent == 0:
                break
            if indent != child_indent:
                continue
        if re.fullmatch(rf"\s+{re.escape(name)}:\s*", line.rstrip("\n")):
            service_at = index
            break
    if service_at is None:
        raise ValueError(f"This fragment declares no service named {name}")
    service_indent = len(lines[service_at]) - len(lines[service_at].lstrip())

    volumes_at = None
    for index in range(service_at + 1, len(lines)):
        line = lines[index]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= service_indent:
            break
        if re.fullmatch(rf"\s*{key}:\s*", line.rstrip("\n")):
            volumes_at = index
            break
    if volumes_at is None and key != "volumes":
        return None
    if volumes_at is None:
        raise ValueError(
            "This Mind's volumes are not written as a block list under the "
            "service, which is the only shape this control can rewrite — edit "
            "the fragment by hand"
        )
    volumes_indent = len(lines[volumes_at]) - len(lines[volumes_at].lstrip())

    end = volumes_at + 1
    entry_indent = ""
    for index in range(volumes_at + 1, len(lines)):
        line = lines[index]
        if not line.strip():
            end = index
            continue
        indent = len(line) - len(line.lstrip())
        # A list may sit at the same depth as its own key (the console writes
        # a new mind's file that way): a dash at that depth is still an entry,
        # and anything else at it is the next key.
        if line.lstrip().startswith("#"):
            pass
        elif indent < volumes_indent or (
                indent == volumes_indent and not re.match(r"-(\s|$)", line.lstrip())):
            break
        if line.lstrip().startswith("-") and not entry_indent:
            entry_indent = line[: len(line) - len(line.lstrip())]
        end = index + 1
    return volumes_at + 1, end, entry_indent or " " * (volumes_indent + 2)


class SaveResultUnreadable(ValueError):
    """The file as this save would write it cannot be read (it does not parse, or
    parses into a shape the editor cannot read), though the file on the host can.

    The fault is in the save, not in anything on the host."""


class WritableRefused(ValueError):
    """A writable folder was asked for a mind without the operator role that is, or
    is inside, something an operator runs or trusts."""


# ---------------------------------------------------------------------------
# What an operator runs is never writable by a mind without the operator role
# (story 939; Daniel, 7:27 and 7:40 PM, 29 November 2026)
# ---------------------------------------------------------------------------

#: The same list as PROTECTED_IN_CHECKOUT and PROTECTED_IN_DEV in
#: tools/stateless/mind_mounts/mind_mounts.py, where each entry says how it was
#: found; a test keeps the two equal. Paths are relative to the hive-mind
#: checkout and to the Dev folder. The console's own source, the gateway and
#: the core library are on the list because the console and the gateway run
#: from this bind mount: a mind given a writable folder that holds the
#: checkout could edit the code they run, and that code holds every key
#: (review 887, J6).
PROTECTED_IN_CHECKOUT = (
    "docker-compose*.yml", "docker-compose*.yaml",
    "compose.yaml", "compose.yml", "compose.override.yml", "compose.override.yaml",
    "modules/*/docker-compose*.yml",
    "minds/*/container", "modules/hive-tools", "modules/hive/src",
    "nervous-system", "core", "installer", "scripts",
    "tools/stateless/mind_mounts", "tools/stateless/release_record",
    "tools/stateless/key_migration", "tools/stateless/stash_recreate",
    ".git", ".gitmodules", "pre-push*",
)
PROTECTED_IN_DEV = ("hive-edge-minds",)


def _checkout_rel(var: str, env_file: Path | None) -> str | None:
    """Where the hive-mind checkout is below what `${var}` names: "." when the
    variable is the checkout itself, a relative path when the checkout is inside
    it, None when it is somewhere else."""
    if var in _CHECKOUT_VARS:
        return "."
    root = _root_for_var(var)
    if root is None:
        return None
    base = _host_value(root.compose_var, env_file)
    if not base:
        return None
    base, checkout = posixpath.normpath(base), posixpath.normpath(hive_mind_project_path())
    if checkout == base:
        return "."
    if not checkout.startswith(base.rstrip("/") + "/"):
        return None
    return posixpath.relpath(checkout, base)


def _protected_below(var: str, env_file: Path | None) -> list[str]:
    """What an operator runs, as paths below what `${var}` names, for what this
    console can see (a pattern that matches nothing is not listed: a mount of a
    path that is not there makes Docker create it)."""
    root = _root_for_var(var)
    found: list[str] = []
    checkout = _checkout_rel(var, env_file)
    if root is not None:
        base = Path(root.console_path)
        for name in PROTECTED_IN_DEV:
            found.append(name)
        if checkout not in (None, "."):
            for pattern in PROTECTED_IN_CHECKOUT:
                if pattern == TOOLS_SOURCE:
                    continue          # hidden by a mask, not an overlay
                for hit in sorted(base.glob(f"{checkout}/{pattern}")):
                    found.append(posixpath.relpath(str(hit), str(base)))
    elif checkout == ".":
        base = Path(hive_mind_project_path())
        for pattern in PROTECTED_IN_CHECKOUT:
            if pattern == TOOLS_SOURCE:
                continue
            found.extend(posixpath.relpath(str(hit), str(base)) for hit in sorted(base.glob(pattern)))
    return [p for p in dict.fromkeys(found) if p != "."]


def _under(inner: str, outer: str) -> bool:
    return outer in ("", ".") or inner == outer or inner.startswith(outer.rstrip("/") + "/")


def refuses_writable(spec: str, env_file: Path | None = None) -> str | None:
    """Why a writable mount of this spec may not be given to a mind without the
    operator role: it is, or is inside, something an operator runs. None when it
    is fine (a folder above such a path is fine: the path is laid over read-only)."""
    parts = _split_spec(spec)
    match = _SOURCE_RE.fullmatch(parts[0]) if parts else None
    if not match:
        return None
    rel = posixpath.normpath((match.group("rel") or "").strip("/") or ".")
    for protected in _protected_below(match.group("var"), env_file):
        if rel != "." and _under(rel, protected):
            return protected
    return None


def required_overlays(specs: list[str], env_file: Path | None = None) -> list[str]:
    """The read-only mounts that lay what an operator runs over each writable mount
    in `specs` that is above it, one at each container path."""
    out: list[str] = []
    for spec in specs:
        parts = _split_spec(spec)
        match = _SOURCE_RE.fullmatch(parts[0]) if parts else None
        if not match or parts[2] == "ro":
            continue
        rel = posixpath.normpath((match.group("rel") or "").strip("/") or ".")
        for protected in _protected_below(match.group("var"), env_file):
            if not _under(protected, rel) or protected == rel:
                continue
            inside = protected if rel == "." else protected[len(rel) + 1:]
            var_part = parts[0] if rel == "." else parts[0][: -len(rel) - 1]
            entry = f"{var_part}/{protected}:{parts[1].rstrip('/')}/{inside}:ro"
            if entry not in out:
                out.append(entry)
    return out


# ---------------------------------------------------------------------------
# The tools' source is never in a mind's container (story 891)
# ---------------------------------------------------------------------------

#: Where the Hive Tools source sits in the hive-mind checkout. It is the
#: human-approval boundary and holds the Docker socket's gatekeeper, so no mind
#: may read or change it, however it gets a folder.
TOOLS_SOURCE = "modules/hive-tools"

#: What the console lays over every place the tools' source would appear in a
#: mind: an empty, unreadable, unwritable folder, so nothing of the source is
#: there. Stash's own fragment hides its other folders the same way.
MASK_OPTIONS = "size=1k,mode=0"

#: Where the tools' source sits in the image every mind runs: the console lays a
#: mask there when it creates a mind, and a folder save never takes it away.
IMAGE_TOOLS_MASK = f"/usr/src/app/{TOOLS_SOURCE}:{MASK_OPTIONS}"

#: The secret places of the checkout that no folder grant brings into a mind,
#: read-only included (review 887, J6): the install's settings file, the
#: gateway's own, and the shared keyring. A file is masked with /dev/null laid
#: over it — a tmpfs cannot land on a file — and a folder with an empty tmpfs,
#: as the example stack and the check program both do. A backup of a settings
#: file (``.env.<when>``) carries the same credentials and is masked the same
#: way (review 887, minor on J6); it is found by listing the folders the
#: settings files sit in when the masks are written, not by a fixed name.
SECRET_FILES_IN_CHECKOUT = (".env", "nervous-system/.env")
SECRET_FOLDERS_IN_CHECKOUT = ("data/keyring",)
SECRET_IN_CHECKOUT = SECRET_FILES_IN_CHECKOUT + SECRET_FOLDERS_IN_CHECKOUT

#: The folders a settings file sits in, and so do the backups of it an
#: operator leaves beside it: the checkout root for the install's settings,
#: and the gateway's own folder one down for the gateway's — a backup of
#: ``nervous-system/.env`` carries the gateway's credentials (review 887,
#: N7), so the listing that finds the backups reads that folder too.
_SETTINGS_FILE_FOLDERS = ("", "nervous-system")


def _env_files_beside_settings(base: Path) -> list[str]:
    """Every ``.env``-prefixed file in the folders a settings file sits in,
    by checkout-relative path: the install's settings and every backup of it
    an operator has left beside it.

    A folder that cannot be read is said in the log, never answered with an
    empty list in silence (review 887, N9): the masks cannot hide a backup
    that cannot be listed, and the operator hears it here until the folder
    is readable again."""
    found: list[str] = []
    for folder in _SETTINGS_FILE_FOLDERS:
        place = base / folder if folder else base
        try:
            entries = sorted(entry.name for entry in place.iterdir()
                             if entry.name.startswith(".env") and entry.is_file())
        except OSError as exc:
            logging.getLogger("hive-control-plane").error(
                "the checkout folder %s could not be listed (%s), so any "
                "settings-file backup left there is not masked by the next "
                "save; the folder waits to be readable again",
                folder or ".", exc)
            continue
        found.extend(f"{folder}/{name}" if folder else name
                     for name in entries)
    return found

_MASK_RE = re.compile(
    r"^(?P<path>/\S*(?:" + "|".join(re.escape(p) for p in
                                     (TOOLS_SOURCE, *SECRET_FOLDERS_IN_CHECKOUT)) +
    r")):" + re.escape(MASK_OPTIONS) + r"$")

#: Variables whose value is a copy of the hive-mind checkout's root.
_CHECKOUT_VARS = ("HOST_PROJECT_DIR", "HOST_CODE_DIR")


def _host_value(var: str, env_file: Path | None) -> str:
    value = os.getenv(var, "").strip()
    if value or env_file is None:
        return value
    try:
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = ""
    for line in text.splitlines():
        key, sep, rest = line.strip().partition("=")
        if sep and key.strip() == var:
            found = rest.strip().strip("\"'")
    return found


def _tools_below(var: str, env_file: Path | None) -> str:
    """The tools' source as a path under what ``${var}`` names, or ``""`` when
    it is somewhere else. Raises when it cannot be told, which is a refusal and
    never a guess."""
    if var in _CHECKOUT_VARS:
        return TOOLS_SOURCE
    root = _root_for_var(var)
    if root is None:
        return ""
    base = _host_value(root.compose_var, env_file)
    checkout = hive_mind_project_path()
    if not base:
        raise ValueError(
            f"{root.label} is mounted through ${{{root.compose_var}}}, which is not "
            "set, so this console cannot tell where the tools' source sits in it "
            "to hide it")
    base, checkout = posixpath.normpath(base), posixpath.normpath(checkout)
    if checkout != base and not checkout.startswith(base.rstrip("/") + "/"):
        return ""
    below = posixpath.relpath(checkout, base)
    return posixpath.normpath(posixpath.join("" if below == "." else below, TOOLS_SOURCE))


def inside_tools_source(spec: str, env_file: Path | None = None) -> bool:
    """Whether a bind spec mounts the tools' source itself or a folder in it."""
    parts = _split_spec(spec)
    match = _SOURCE_RE.fullmatch(parts[0]) if parts else None
    if not match:
        return False
    below = _tools_below(match.group("var"), env_file)
    rel = posixpath.normpath((match.group("rel") or "").strip("/") or ".")
    return bool(below) and rel != "." and (rel == below or rel.startswith(below + "/"))


def required_masks(specs: list[str], env_file: Path | None = None) -> list[str]:
    """The tmpfs entries that hide the tools' source in a mind that has these
    mounts: one at each container path where a mount would bring it in."""
    masks: list[str] = []
    for spec in specs:
        parts = _split_spec(spec)
        match = _SOURCE_RE.fullmatch(parts[0]) if parts else None
        if not match:
            continue
        below = _tools_below(match.group("var"), env_file)
        if not below:
            continue
        rel = posixpath.normpath((match.group("rel") or "").strip("/") or ".")
        if rel == below or rel.startswith(below + "/"):
            continue  # a mount inside the source: refused when it is asked for
        if rel != "." and not below.startswith(rel + "/"):
            continue  # a folder beside it, not above it
        rest = below if rel == "." else below[len(rel) + 1:]
        entry = f"{parts[1].rstrip('/')}/{rest}:{MASK_OPTIONS}"
        if entry not in masks:
            masks.append(entry)
    return masks


def _secret_places(var: str, env_file: Path | None) -> list[tuple[str, str]]:
    """The checkout's secret places that exist, each as the pair
    (checkout-relative path, path below what ``${var}`` names). Raises when a
    declared root's variable is not set, which is a refusal and never a
    guess, as ``_tools_below`` is. A root whose checkout sits somewhere else
    brings no secret in, so it lists none."""
    if var in _CHECKOUT_VARS:
        prefix = ""
    else:
        root = _root_for_var(var)
        if root is None:
            return []
        checkout = _checkout_rel(var, env_file)
        if checkout is None:
            base = _host_value(root.compose_var, env_file)
            if not base:
                raise ValueError(
                    f"{root.label} is mounted through ${{{root.compose_var}}}, which is not "
                    "set, so this console cannot tell where the checkout's secrets sit in "
                    "it to hide them")
            return []
        prefix = "" if checkout == "." else checkout
    base = Path(hive_mind_project_path())
    found: list[tuple[str, str]] = []
    secrets = list(SECRET_IN_CHECKOUT)
    # A backup of a settings file is masked the same way the file itself is,
    # in whichever folder the file sits (review 887, N7: the gateway's
    # settings file sits one folder down, and its backups carry the
    # gateway's credentials). The listing is read when the masks are written
    # — on every folder save — so a backup made after the last save is masked
    # the next time a folder is saved and the Mind's fragment is written
    # then; a file created inside the container after its start is not a host
    # file any bind could mask, and one left on the host waits for that save.
    for name in _env_files_beside_settings(base):
        if name not in secrets:
            secrets.append(name)
    for secret in secrets:
        try:
            there = (base / secret).exists()
        except OSError as exc:
            # A secret whose folder cannot be read cannot be shown to be
            # there. The fixed places are masked anyway: a grant's contract
            # is to hide them, and an unreadable folder is no reason to
            # leave a secret the very mask exists to prevent. The mask is
            # laid at the container's own path and its source is the mask
            # itself or /dev/null, never a host path, but its target sits
            # inside the checkout bind, so a file missing there is still
            # created on the host by Docker, or the container fails to
            # start when that bind is read-only. The log says the folder
            # waits to be readable again, so the save goes on and the
            # operator hears it (review 887, N9, N13).
            logging.getLogger("hive-control-plane").error(
                "the secret place %s could not be checked because the "
                "folder holding it cannot be read (%s); it is masked "
                "anyway, and the folder waits to be readable again",
                secret, exc)
            there = True
        if there:
            found.append((secret, posixpath.normpath(
                posixpath.join(prefix, secret)) if prefix else secret))
    return found


def required_secret_masks(
    specs: list[str], env_file: Path | None = None
) -> tuple[list[str], list[str]]:
    """The masks that hide the checkout's secret places in a mind that has
    these mounts: one at each container path where a mount would bring one in.
    Returns the tmpfs entries (for the folders) and the /dev/null binds (for
    the files, which a tmpfs cannot land on).

    A grant of any kind is held to it, read-only included (review 887, J6) —
    the harm is a folder granted for work that happens to hold the checkout.
    A grant whose own folder is a secret place is an administrator's explicit
    act and is left as it was asked."""
    tmpfs: list[str] = []
    binds: list[str] = []
    for spec in specs:
        parts = _split_spec(spec)
        match = _SOURCE_RE.fullmatch(parts[0]) if parts else None
        if not match:
            continue
        places = _secret_places(match.group("var"), env_file)
        if not places:
            continue
        rel = posixpath.normpath((match.group("rel") or "").strip("/") or ".")
        target = parts[1].rstrip("/")
        for secret, place in places:
            if rel != "." and not place.startswith(rel + "/"):
                continue  # a folder beside it, not above it
            if place == rel:
                continue  # the grant is the secret place itself
            rest = place if rel == "." else place[len(rel) + 1:]
            container = f"{target}/{rest}"
            if secret in SECRET_FOLDERS_IN_CHECKOUT:
                entry = f"{container}:{MASK_OPTIONS}"
                if entry not in tmpfs:
                    tmpfs.append(entry)
            else:
                entry = f"/dev/null:{container}:ro"
                if entry not in binds:
                    binds.append(entry)
    return tmpfs, binds


def _apply_masks(lines: list[str], name: str, wanted: list[str]) -> list[str]:
    """The fragment's lines with the masks this control owns — the tools'
    source and the secret folders — as it needs them and no others: only
    entries this control wrote are touched."""
    block = _list_block(lines, name, "tmpfs")
    if block is None:
        if not wanted:
            return lines
        v_start, v_end, indent = _volume_block(lines, name)
        volumes_line = lines[v_start - 1]
        key_indent = volumes_line[: len(volumes_line) - len(volumes_line.lstrip())]
        at = v_end
        while at > v_start and not lines[at - 1].strip():
            at -= 1
        added = [f"{key_indent}tmpfs:\n"] + [f"{indent}- {m}\n" for m in wanted]
        return lines[:at] + added + lines[at:]
    start, end, indent = block
    kept: list[str] = []
    have: list[str] = []
    for line in lines[start:end]:
        spec = _entry_spec(line)
        if spec is not None and _MASK_RE.fullmatch(spec):
            if spec == IMAGE_TOOLS_MASK:
                if spec not in have:
                    have.append(spec)
                    kept.append(line)
                continue
            if spec in wanted and spec not in have:
                have.append(spec)
                kept.append(line)
            continue
        kept.append(line)
    tail = [f"{indent}- {m}\n" for m in wanted if m not in have]
    at = len(kept)
    while at > 0 and not kept[at - 1].strip():
        at -= 1
    kept[at:at] = tail
    return lines[:start] + kept + lines[end:]


def save_mounts(
    name: str, rows: list[dict[str, Any]], revision: str, operator: bool = False
) -> dict[str, Any]:
    """Write the chosen folders into this Mind's fragment.

    Every other line and every comment is left exactly as it was: only the
    entries this control owns are rewritten. The result is parsed and compared
    against what was asked for before it replaces the file, so a save that
    would leave the fragment unreadable, or drop a mount the Mind needs to
    boot, refuses whole rather than landing.

    The save carries the revision the page read. Two tabs editing one Mind
    otherwise overwrite each other with no sign of it: the second save's
    response lists exactly what that tab intended, and the mount the first one
    added is gone from the file and from the recreated container.
    """
    target = compose_target(name)
    source = target.fragment
    if not source.is_file():
        raise NoComposeFile(
            "This Mind's container is not defined by a compose file this console "
            "can reach, so its folders are set where that file lives"
        )
    if not revision:
        raise ValueError("A save must carry the revision the page read")

    defined = compose_variables(target.env_file)
    wanted: list[str] = []
    seen_targets: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Each mount is an object")
        root = _root(str(row.get("root") or ""))
        if "writable" not in row:
            raise ValueError("Each mount says whether it is writable")
        if defined is not None and root.compose_var not in defined:
            # An undefined variable expands to nothing, so the bind source
            # becomes an absolute path at the filesystem root: a folder Docker
            # creates empty and root-owned, while the panel shows the one that
            # was picked.
            raise ValueError(
                f"{root.label} is mounted through ${{{root.compose_var}}}, which "
                f"{target.env_file} does not define — set it there first"
            )
        asked = str(row.get("path") or "").strip().strip("/")
        segments = asked.split("/")
        # Judged before the name rule, which turns any dot-leading name away as
        # malformed and would hide the real reason. A path that is absolute or
        # climbs with `..` is left to resolve_folder, so the root and containment
        # refusals still come first for it.
        if (row["writable"] and not operator and ".git" in segments and ".." not in segments
                and not str(row.get("path") or "").strip().startswith(("/", "\\"))):
            raise WritableRefused(
                f"{root.label}/{asked} cannot be given to this mind to write: a Git folder "
                "is protected, because what is written in it runs when an operator uses "
                "the checkout. It is changed only by an operator on the host, and no "
                "folder grant makes it writable.")
        relative = resolve_folder(root, str(row.get("path") or ""))
        spec = mount_spec(root, relative, bool(row["writable"]))
        if row["writable"] and not operator:
            inside = refuses_writable(spec, target.env_file)
            if inside:
                raise WritableRefused(
                    f"{root.label}{'/' + relative if relative else ''} cannot be given to this "
                    f"mind to write: it is {inside}, which an operator runs or trusts, and only "
                    "a mind that holds the operator role may write that. Give it read access "
                    "or give the mind the operator role.")
        if inside_tools_source(spec, target.env_file):
            raise ValueError(
                "That folder is part of the Hive Tools source, which no mind may "
                "see or change; it cannot be given to a mind")
        bind_target = _split_spec(spec)[1]
        if bind_target in seen_targets:
            raise ValueError(
                f"Two folders would both mount at {bind_target} — rename one or drop it"
            )
        seen_targets.add(bind_target)
        wanted.append(spec)

    original = source.read_text(encoding="utf-8")
    if revision_of(original) != revision:
        raise StaleFragment(
            "This Mind's compose file changed since this page read it. Reload "
            "and make the change again — saving now would drop whatever else "
            "was written."
        )
    try:
        document = yaml.safe_load(original)
    except yaml.YAMLError as exc:
        raise ValueError(
            "Nothing was saved: this Mind's container file on the host does not parse "
            f"({exc}). It has to be mended by hand on the host, so ask an operator to "
            "look at it before saving again.") from exc
    before = _service_volumes(document, target.service)
    infrastructure = [spec for spec in before if _project_row(spec) is None]

    lines = original.splitlines(keepends=True)
    # A file whose last line has no newline would otherwise have an appended
    # entry glued onto it, which parses as something else entirely and is
    # then reported as a save that would drop an infrastructure mount.
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] = lines[-1] + "\n"
    start, end, indent = _volume_block(lines, target.service)
    newline = "\n"
    rewritten: list[str] = []
    remaining = list(wanted)
    for line in lines[start:end]:
        spec = _entry_spec(line)
        if spec is None or _project_row(spec) is None:
            rewritten.append(line)
            continue
        if remaining:
            rewritten.append(f"{indent}- {remaining.pop(0)}{newline}")
        # else: this folder was removed, so its entry goes with it.
    if remaining:
        tail = [f"{indent}- {spec}{newline}" for spec in remaining]
        at = len(rewritten)
        while at > 0 and not rewritten[at - 1].strip():
            at -= 1
        rewritten[at:at] = tail

    candidate_lines = lines[:start] + rewritten + lines[end:]
    # The tools' source is hidden wherever these mounts would bring it in. This
    # is judged from every mount the Mind will have, the ones this control does
    # not own included, and applied on every save, so a Mind made before this
    # existed gets it the next time its folders are saved.
    after_specs = [spec for spec in infrastructure] + wanted
    secret_tmpfs, secret_binds = required_secret_masks(after_specs, target.env_file)
    candidate_lines = _apply_masks(
        candidate_lines, target.service,
        required_masks(after_specs, target.env_file) + secret_tmpfs)
    # What an operator runs is laid over, read-only, on every writable folder above
    # it, unless the mind holds the operator role. Entries already there are kept.
    overlays: list[str] = []
    if not operator:
        have = {(_split_spec(spec) or ("", ""))[1] for spec in after_specs}
        overlays = [o for o in required_overlays(wanted, target.env_file)
                    if _split_spec(o)[1] not in have]
        if overlays:
            v_start, v_end, v_indent = _volume_block(candidate_lines, target.service)
            at = v_end
            while at > v_start and not candidate_lines[at - 1].strip():
                at -= 1
            candidate_lines[at:at] = [f"{v_indent}- {o}{newline}" for o in overlays]
    # The secret files a grant brings in are masked with /dev/null laid over
    # them, whatever the grant's kind (review 887, J6). Entries already there
    # are kept; the bind is infrastructure, so a save never rewrites or drops
    # one it did not write.
    have_specs = set(after_specs)
    have_specs.update(overlays)
    binds = [b for b in secret_binds if b not in have_specs]
    if binds:
        v_start, v_end, v_indent = _volume_block(candidate_lines, target.service)
        at = v_end
        while at > v_start and not candidate_lines[at - 1].strip():
            at -= 1
        candidate_lines[at:at] = [f"{v_indent}- {b}{newline}" for b in binds]
    candidate = "".join(candidate_lines)

    try:
        parsed = yaml.safe_load(candidate)
        after = _service_volumes(parsed, target.service)
    except (yaml.YAMLError, ValueError) as exc:
        raise SaveResultUnreadable(
            "That save could not be completed: the container file this Mind would have "
            f"been left with cannot be read ({exc}): it does not parse, or it parses "
            "into a shape this control cannot read. Nothing was written, and the file on "
            "the host is as it was. This is a fault in the save itself, not something "
            "to mend on the host; it has been logged for whoever looks after this site."
        ) from exc
    dropped = [spec for spec in infrastructure if spec not in after]
    if dropped:
        raise ValueError(
            "That save would drop a mount this Mind needs to boot: " + ", ".join(dropped)
        )
    if [spec for spec in after if _project_row(spec) is not None] != \
            wanted + [o for o in overlays if _project_row(o) is not None]:
        raise ValueError(
            "That save did not write the folders that were chosen, so nothing "
            "was written at all — this fragment's volumes are in a shape this "
            "control cannot rewrite"
        )

    # Written through a symlink rather than over it: replacing the link leaves
    # whatever else reads the real path on the old content with nothing to say
    # it diverged.
    source = source.resolve()
    stat = source.stat()
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="", dir=str(source.parent),
        prefix=".compose-", suffix=".tmp", delete=False,
    )
    try:
        with handle as stream:
            stream.write(candidate)
        os.chmod(handle.name, stat.st_mode & 0o7777)
        # This console runs as root inside its container and the fragment is
        # in Daniel's own checkout. A new inode owned by root is a file he can
        # no longer edit, and a `git checkout` touching that path fails.
        try:
            os.chown(handle.name, stat.st_uid, stat.st_gid)
        except (OSError, AttributeError):
            pass
        os.replace(handle.name, source)
    except BaseException:
        Path(handle.name).unlink(missing_ok=True)
        raise
    return read_mounts(name)
