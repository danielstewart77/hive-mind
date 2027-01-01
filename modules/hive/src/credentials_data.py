"""The shared secrets left on the /settings credentials tab, and the files
they live in.

The gateway and the memory store no longer have a shared secret: each keys
credentials per holder, and `holder_credentials` is the page's path to those.
What is left here is the two admin tokens — which guard the minting routes
themselves and are held by more files than this container can see — the
hive-tools API token, which is issued per consumer from hive-tools' own
token store in Postgres with no symmetric env copy, and the GitHub PAT.

None of the four is rotatable from the page, each for a reason it states.
What this module still owns is reading a value out of a `.env` and writing one
back into it, which `holder_credentials` uses for every per-holder rotation.

The GitHub PAT is the one thing here that is settable: GitHub has no rotation
API, so the console cannot mint one — but once a replacement is generated in
the GitHub UI, its two live homes on this host are ~/.git-credentials (git's
credential.helper store) and ~/.config/gh/hosts.yml (the gh CLI, which keeps
the token in two oauth_token fields). Both are file edits, so the tab accepts
a pasted PAT, verifies it against api.github.com before touching anything, and
writes both files. Nothing needs a restart — both are read per invocation.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Each .env is bind-mounted into this container as a single file, so the
# usual write-temp-then-os.replace dance is impossible: renaming over a
# bind-mount target fails with EBUSY, and even if it didn't, the new inode
# would leave the mount pointing at the old one. Rewriting in place is the
# only thing that works here, so a copy of the original goes to this
# console-owned directory first — a truncated nervous-system/.env would
# take the hive down with it.
BACKUP_DIR = Path(os.environ.get("ENV_BACKUP_DIR", "/data/env-backups"))

# Every write here is read-modify-write over a file several credentials share
# — nervous-system/.env alone holds four of the five. The rotate route is an
# async def doing blocking IO, so FastAPI runs it in a threadpool and two
# clicks genuinely overlap: both read the same original, both write their own
# key onto it, and the second one's copy silently drops the first one's. Both
# then report complete, the audit log records no skips, and the operator
# restarts the hive on the strength of that. The install path got a lock for
# the far cheaper double-clicked-button case; this one mutates the secrets.
_WRITE_LOCK = threading.RLock()

#: The `.env` files this console reads and writes, by label, as this
#: container sees them. This is the hive on Daniel's workstation, where each
#: service keeps its own file; it is what `HIVE_ENV_FILES` falls back to.
DEFAULT_ENV_FILES: dict[str, Path] = {
    "nervous_system": Path("/env_nervous_system/.env"),
    "hive_mind": Path("/env_hive_mind/.env"),
    "skippy": Path("/env_edge/skippy/.env"),
    "mordecai": Path("/env_edge/mordecai/.env"),
    "hive_tools": Path("/env_hive_tools/.env"),
}


def env_files_from(raw: str | None) -> dict[str, Path]:
    """The env-file map `HIVE_ENV_FILES` describes, or the default when unset.

    A JSON object of label to absolute path inside this container, e.g.
    `{"nervous_system": "/env_hive/.env"}` for an installed hive whose
    services share one `.env`. It replaces the default whole: a label left out
    is a file this console does not have, and every location naming it is
    skipped. Malformed is refused rather than read as unset — falling back
    would point a console at another hive's files.
    """
    if raw is None or not raw.strip():
        return dict(DEFAULT_ENV_FILES)
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"HIVE_ENV_FILES is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("HIVE_ENV_FILES must be a JSON object of label to path")
    files: dict[str, Path] = {}
    for label, path in parsed.items():
        if not str(label).strip() or not isinstance(path, str) or not path.startswith("/"):
            raise ValueError(
                f"HIVE_ENV_FILES: {label!r} must map to an absolute path, got {path!r}"
            )
        files[str(label).strip()] = Path(path)
    return files


ENV_FILES: dict[str, Path] = env_files_from(os.environ.get("HIVE_ENV_FILES"))

# The GitHub PAT's two live homes, bind-mounted as single files like the
# .env files above (same EBUSY constraint — rewrite in place only).
GIT_CREDENTIALS_PATH = Path("/gh/.git-credentials")
GH_HOSTS_PATH = Path("/gh/hosts.yml")

GITHUB_API_USER_URL = "https://api.github.com/user"

_KEY_LINE_RE_TEMPLATE = r"^{key}=.*$"


class Unreadable(Exception):
    """This file exists but its text could not be read."""


def _read_text(path: Path) -> str:
    """Read a credential file, or say why not in one exception type.

    A permissions refusal and a stray non-UTF-8 byte are the same event to
    every caller here: this file cannot be consulted. Left unguarded they
    propagate out of list_credentials and take the whole credentials tab down
    with them, so one unreadable file hides the other six.
    """
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise Unreadable(str(path)) from exc


def _read_env_value(path: Path, key: str) -> str | None:
    """The value the services would load, or None if this file has no say.

    Deliberately the *last* occurrence: docker compose's env_file and
    python-dotenv both take the last, and a hand-edited .env carrying a stale
    duplicate is exactly where reading the first tells the operator a value
    the running service has never seen.
    """
    if not path.is_file():
        return None
    matches = re.findall(
        _KEY_LINE_RE_TEMPLATE.format(key=re.escape(key)), _read_text(path), flags=re.MULTILINE
    )
    if not matches:
        return None
    value = matches[-1].split("=", 1)[1]
    # Without the quotes a value was written in, as compose and dotenv load
    # it. The hive installer writes every value single-quoted, so that a `$`
    # in a password is not an interpolation; read with them, a credential is
    # presented to its service as `'abc'` and refused.
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return value


def _redact(value: str | None) -> str | None:
    if not value:
        return value
    if len(value) <= 4:
        return "****"
    return f"...{value[-4:]}"


def _backup(text: str, label: str, key: str) -> None:
    """Copy a credential file aside before it is rewritten.

    Created 0600 by the open() itself rather than chmod'd afterwards — every
    token the hive has ever held ends up in this directory, and the window
    between a 0644 write and a later chmod is a window where all of them are
    world-readable. O_EXCL with a counter because two rotations inside the
    same second would otherwise write the same filename, and the loser's
    pre-rotation value is then the one copy that no longer exists anywhere.
    """
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    for attempt in range(1000):
        suffix = "" if attempt == 0 else f"-{attempt}"
        destination = BACKUP_DIR / f"{label}-{key}-{stamp}{suffix}.env"
        try:
            handle = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(handle, "w") as backup_file:
            backup_file.write(text)
        return
    raise OSError(f"could not find a free backup name for {label}-{key}")


def _rewrite_in_place(path: Path, updated: str, original: str) -> None:
    """Overwrite this file, putting its old contents back if the write fails.

    open(path, "w") truncates before it writes, so a write that fails partway
    — ENOSPC, an EIO on the bind mount, a remount taken mid-write — leaves the
    file empty while the caller reports "not written". The operator reads that
    as "nothing happened to that file" and finds out otherwise when every
    service comes up with no configuration at all. The backup this module
    takes was never wired to a restore; this is that restore.
    """
    try:
        with open(path, "w") as handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        try:
            with open(path, "w") as handle:
                handle.write(original)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            # The copy in BACKUP_DIR is now the only one. Say so loudly
            # rather than reporting the original failure as the whole story.
            raise
        raise


def _write_env_value(path: Path, key: str, new_value: str, label: str = "env",
                     backup: bool = True) -> bool:
    """Replace KEY=... in place. Returns False if the key isn't in this file.

    The write preserves the inode (see BACKUP_DIR's note): mode and ownership
    are therefore untouched by construction.
    """
    if not path.is_file():
        return False
    text = _read_text(path)
    # Every occurrence, not the first. A stale duplicate lower down the file
    # is what hand-edits leave behind, and it is the one the service loads —
    # rotating only the first reports a success the running process disagrees
    # with, permanently and silently. The replacement is a lambda because a
    # string replacement expands \1 and \g<name> inside the new value.
    updated_text, count = re.subn(
        _KEY_LINE_RE_TEMPLATE.format(key=re.escape(key)),
        lambda _match: f"{key}={new_value}",
        text,
        flags=re.MULTILINE,
    )
    if not count:
        return False
    if backup:
        _backup(text, label, key)
    _rewrite_in_place(path, updated_text, text)
    return True


def _unwritable_reason(path: Path) -> str | None:
    """Why this path cannot take a write, or None when it can.

    A credential lives in several files and each one is written on its own, so
    "it did not happen" is never the whole answer — the operator needs to know
    whether to create a file, delete a Docker-made directory, or add a missing
    key. hive_tools' .env is a directory on every host where compose created
    the bind source before hive-tools was cloned, which is the case that used
    to vanish into a reported success.
    """
    if path.is_dir():
        return f"{path} is a directory, not a file"
    if not path.exists():
        return f"no file at {path}"
    if not path.is_file():
        return f"{path} is not a regular file"
    return None


def _write_location(path: Path, key: str, new_value: str, label: str,
                    backup: bool = True) -> dict[str, Any]:
    """One atomic write, reported on its own terms. Never raises.

    `backup=False` keeps no copy of the file aside: a mind's key being
    replaced must not survive in a backup (requirement 22)."""
    row: dict[str, Any] = {
        "file": label,
        "path": str(path),
        "env_key": key,
        "written": False,
        "reason": None,
    }
    reason = _unwritable_reason(path)
    if reason is not None:
        row["reason"] = reason
        return row
    try:
        wrote = _write_env_value(path, key, new_value, label=label, backup=backup)
    except Unreadable as exc:
        # A non-UTF-8 byte is a ValueError, not an OSError, so a guard written
        # for the latter never saw it — and the caller turns a stray
        # ValueError into a 400 with no per-location report at all, which is
        # the split-brain this function exists to prevent.
        cause = exc.__cause__
        row["reason"] = (
            f"could not be read: {cause.strerror or cause}"
            if isinstance(cause, OSError)
            else "file is not readable as text"
        )
        return row
    except OSError as exc:
        # A read-only mount, a permissions refusal, a full disk. One file
        # failing this way must not deny the rest of the hive its rotation.
        row["reason"] = f"could not be written: {exc.strerror or exc}"
        return row
    if not wrote:
        row["reason"] = f"{key} is not in this file"
        return row
    row["written"] = True
    return row


def _write_file_in_place(path: Path, text: str, label: str, key: str, original: str) -> None:
    """Back up, then overwrite in place — same inode discipline as the env writer."""
    _backup(original, label, key)
    _rewrite_in_place(path, text, original)


def _summarise(rows: list[dict[str, Any]]) -> str:
    return "; ".join(f"{row['file']}: {row['reason']}" for row in rows if not row["written"])


# Each location is (env-file label, literal key in that file). The key name
# can differ from the credential's own key where a file names it something
# else; a rotation writes every listed location with the same value.
CREDENTIAL_GROUPS: list[dict[str, Any]] = [
    {
        "key": "comms_admin_bearer_token",
        # The last four of an administrator credential or the shared
        # tools token are never shown, on this page or anywhere else it is
        # read back (review 887, nit).
        "preview": False,
        "label": "Hive Comms admin token",
        "rotatable": False,
        "manual_reason": (
            "Held by the gateway and this console, which presents it on every "
            "admin call it makes. No mind is given it any more (feature 834); "
            "the skippy and mordecai lines below, and any line left in a real "
            "mind's compose file, are removed from each mind on the host "
            "(item 842). Rotating it from here would blind the console "
            "mid-rotation, so it is rotated by hand."
        ),
        "locations": [
            ("nervous_system", "COMMS_ADMIN_BEARER_TOKEN"),
            ("skippy", "COMMS_ADMIN_BEARER_TOKEN"),
            ("mordecai", "COMMS_ADMIN_BEARER_TOKEN"),
        ],
        "restart_targets": ["hive-comms container", "skippy.service", "mordecai.service"],
    },
    {
        "key": "lucent_admin_bearer_token",
        # The last four of an administrator credential or the shared
        # tools token are never shown, on this page or anywhere else it is
        # read back (review 887, nit).
        "preview": False,
        "label": "Lucent admin token",
        "rotatable": False,
        "manual_reason": (
            "Guards the memory store's own minting route, which is how every "
            "other credential on this page is issued. Rotating it from here "
            "would take the console's ability to mint away mid-rotation."
        ),
        "locations": [
            ("nervous_system", "LUCENT_ADMIN_BEARER_TOKEN"),
            ("hive_tools", "LUCENT_ADMIN_BEARER_TOKEN"),
        ],
        "restart_targets": ["hive-lucent (nervous-system container)", "hive-tools container"],
    },
    {
        "key": "hive_tools_token",
        # The last four of an administrator credential or the shared
        # tools token are never shown, on this page or anywhere else it is
        # read back (review 887, nit).
        "preview": False,
        "label": "Hive Tools API token",
        "rotatable": False,
        "manual_reason": (
            "Issued per-consumer from hive-tools' own token store (the "
            "Postgres tools.api_tokens table, sha256-hashed) — there is no symmetric "
            "env value to fan out. This is the shared service token; a mind's "
            "own key is registered with the tools at creation and listed per "
            "holder under the tools. Mint a replacement via hive-tools' "
            "token admin, then update each consumer's HIVE_TOOLS_TOKEN by hand."
        ),
        "locations": [
            ("hive_mind", "HIVE_TOOLS_TOKEN"),
            ("skippy", "HIVE_TOOLS_TOKEN"),
            ("mordecai", "HIVE_TOOLS_TOKEN"),
        ],
        "restart_targets": [],
    },
    {
        "key": "github_pat",
        "label": "GitHub personal access token",
        "rotatable": False,
        "settable": True,
        "note": (
            "GitHub has no rotation API — generate the replacement in the "
            "GitHub UI, then paste it here. It is verified against "
            "api.github.com before ~/.git-credentials and gh's hosts.yml "
            "are touched. No restarts: both are read per invocation."
        ),
        "locations": [],
        "restart_targets": [],
    },
]


_GIT_CREDENTIALS_GITHUB_RE = re.compile(
    r"^https://(?P<user>[^:@/]+)(?::(?P<token>[^@/]*))?@github\.com$", flags=re.MULTILINE
)
_GH_HOSTS_OAUTH_RE = re.compile(r"^(?P<prefix>\s*oauth_token:\s*)(?P<token>\S+)\s*$", flags=re.MULTILINE)
_GH_HOSTS_HOST_RE = re.compile(r"^(?P<host>[^\s#][^:]*):\s*$", flags=re.MULTILINE)

GH_HOSTS_HOST = "github.com"


def _gh_hosts_github_block(text: str) -> tuple[int, int]:
    """The span of the github.com host block in gh's hosts.yml.

    hosts.yml is keyed by host at column zero, and gh writes oauth_token twice
    inside each block — once under users.<login>, once at the host level. An
    unanchored oauth_token match therefore reaches an enterprise host or a
    second account and overwrites its token with github.com's, destroying a
    credential this console was never asked to touch and reporting the count
    as evidence of thoroughness. Returns (0, 0) when there is no such block.
    """
    for match in _GH_HOSTS_HOST_RE.finditer(text):
        if match.group("host").strip() != GH_HOSTS_HOST:
            continue
        start = match.end()
        following = _GH_HOSTS_HOST_RE.search(text, start)
        return start, following.start() if following else len(text)
    return 0, 0


def _replace_github_oauth(text: str, token: str) -> tuple[str, int]:
    start, end = _gh_hosts_github_block(text)
    if start == end:
        return text, 0
    block, count = _GH_HOSTS_OAUTH_RE.subn(
        lambda match: f"{match.group('prefix')}{token}", text[start:end]
    )
    return text[:start] + block + text[end:], count


def _github_oauth_tokens(text: str) -> list[str]:
    start, end = _gh_hosts_github_block(text)
    if start == end:
        return []
    return [match.group("token") for match in _GH_HOSTS_OAUTH_RE.finditer(text[start:end])]


def _github_pat_locations() -> tuple[list[dict[str, Any]], bool]:
    rows = []
    values_seen = set()

    unreadable_seen = False

    token = None
    git_unreadable = False
    if GIT_CREDENTIALS_PATH.is_file():
        try:
            match = _GIT_CREDENTIALS_GITHUB_RE.search(_read_text(GIT_CREDENTIALS_PATH))
        except Unreadable:
            git_unreadable = unreadable_seen = True
        else:
            token = match.group("token") if match else None
    if token:
        values_seen.add(token)
    rows.append(
        {
            "file": "git_credentials",
            "path": str(GIT_CREDENTIALS_PATH),
            "env_key": "github.com",
            "present": bool(token),
            "unreadable": git_unreadable,
            "preview": _redact(token),
        }
    )

    hosts_tokens: list[str] = []
    hosts_unreadable = False
    if GH_HOSTS_PATH.is_file():
        try:
            hosts_tokens = _github_oauth_tokens(_read_text(GH_HOSTS_PATH))
        except Unreadable:
            hosts_unreadable = unreadable_seen = True
    values_seen.update(t for t in hosts_tokens if t)
    rows.append(
        {
            "file": "gh_hosts",
            "path": str(GH_HOSTS_PATH),
            "env_key": f"oauth_token x{len(hosts_tokens)}" if hosts_tokens else "oauth_token",
            "present": bool(hosts_tokens),
            "unreadable": hosts_unreadable,
            "preview": _redact(hosts_tokens[0]) if hosts_tokens else None,
        }
    )
    return rows, len(values_seen) <= 1 and not unreadable_seen


def _verify_github_pat(token: str) -> str:
    """Ask GitHub who this token belongs to. Raises ValueError if it's no good."""
    request = urllib.request.Request(
        GITHUB_API_USER_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "hive-console-credentials",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response).get("login", "")
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            raise ValueError("GitHub rejected that token (401) — nothing was written") from exc
        raise ValueError(f"GitHub API answered {exc.code} — nothing was written") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"Could not reach GitHub to verify the token: {exc.reason}") from exc


def _substitute_github_token(
    path: Path,
    label: str,
    key: str,
    rewrite: Any,
    absent_reason: str,
    count_suffix: bool = False,
) -> dict[str, Any]:
    """Rewrite every match in one credential file. Never raises.

    count_suffix reports how many occurrences were replaced, matching what the
    status listing shows for that file: gh's hosts.yml carries the token once
    per user plus once at the host level, and a bare "written" would hide a
    file that took one of three.
    """
    row: dict[str, Any] = {
        "file": label,
        "path": str(path),
        "env_key": key,
        "written": False,
        "reason": None,
    }
    reason = _unwritable_reason(path)
    if reason is not None:
        row["reason"] = reason
        return row
    try:
        text = path.read_text()
        updated, count = rewrite(text)
        if not count:
            row["reason"] = absent_reason
            return row
        _write_file_in_place(path, updated, label, key, text)
    except OSError as exc:
        row["reason"] = f"could not be written: {exc.strerror or exc}"
        return row
    except UnicodeDecodeError:
        row["reason"] = "file is not readable as text"
        return row
    row["env_key"] = f"{key} x{count}" if count_suffix else key
    row["written"] = True
    return row


def set_github_pat(token: str) -> dict[str, Any]:
    token = token.strip()
    # isascii before isspace: a paste out of a browser or a password manager
    # picks up zero-width spaces and smart quotes, which are not isspace() and
    # survive to urllib, where building the Authorization header raises
    # UnicodeEncodeError — uncaught by the HTTPError/URLError handlers below,
    # so the operator gets a 500 instead of being told the paste is bad.
    if not token or not token.isascii() or any(c.isspace() for c in token):
        raise ValueError("That doesn't look like a token")

    login = _verify_github_pat(token)

    # Two files, two atomic actions, reported the same way a rotation's five
    # are. git's store and gh's hosts.yml are written by different tools and
    # go missing independently; one succeeding says nothing about the other.
    with _WRITE_LOCK:
        locations = [
            _substitute_github_token(
                GIT_CREDENTIALS_PATH,
                "git_credentials",
                "github.com",
                lambda text: _GIT_CREDENTIALS_GITHUB_RE.subn(
                    lambda m: f"https://{m.group('user')}:{token}@github.com",  # secret-guard: allow — template, not a value
                    text,
                ),
                "no github.com entry in this file",
            ),
            _substitute_github_token(
                GH_HOSTS_PATH,
                "gh_hosts",
                "oauth_token",
                lambda text: _replace_github_oauth(text, token),
                f"no {GH_HOSTS_HOST} oauth_token entry in this file",
                count_suffix=True,
            ),
        ]
    written = [
        {"file": row["file"], "env_key": row["env_key"]} for row in locations if row["written"]
    ]

    if not written:
        raise ValueError(
            "Token verified, but neither credential file could take it — "
            + _summarise(locations)
        )

    return {
        "key": "github_pat",
        "label": "GitHub personal access token",
        "login": login,
        "preview": _redact(token),
        "locations": locations,
        "written": written,
        "complete": all(row["written"] for row in locations),
        "restart_targets": [],
    }


def _group_status(group: dict[str, Any]) -> dict[str, Any]:
    if group["key"] == "github_pat":
        location_rows, in_sync = _github_pat_locations()
    else:
        location_rows = []
        values_seen = set()
        blank_seen = False
        unreadable_seen = False
        for file_label, env_key in group["locations"]:
            path = ENV_FILES.get(file_label)
            if path is None:
                # Not a file this console was given (`HIVE_ENV_FILES`).
                continue
            try:
                value = _read_env_value(path, env_key)
            except Unreadable:
                unreadable_seen = True
                value = None
                unreadable = True
            else:
                unreadable = False
            # A key present with no value is not a configured credential. It
            # used to render as "set" — preview is empty, and the template
            # falls back to that word — over a hive holding no shared secret
            # at all, with every location agreeing and in_sync reading true.
            if value:
                values_seen.add(value)
            elif value == "":
                blank_seen = True
            location_rows.append(
                {
                    "file": file_label,
                    "path": str(path),
                    "env_key": env_key,
                    "present": bool(value),
                    "unreadable": unreadable,
                    "preview": (_redact(value)
                                if group.get("preview", True) else None),
                }
            )
        in_sync = len(values_seen) <= 1 and not blank_seen and not unreadable_seen
    return {
        "key": group["key"],
        "label": group["label"],
        "rotatable": group["rotatable"],
        "settable": group.get("settable", False),
        "note": group.get("note"),
        "manual_reason": group.get("manual_reason"),
        "restart_targets": group["restart_targets"],
        "locations": location_rows,
        "in_sync": in_sync,
    }


def list_credentials() -> list[dict[str, Any]]:
    return [_group_status(group) for group in CREDENTIAL_GROUPS]


def rotate_credential(key: str) -> dict[str, Any]:
    """Refuse, naming the reason this credential is not rotated from here.

    Every group left on this page is rotated by hand, each for a different
    reason, and the route still exists so that pressing a stale button in an
    open tab answers with the reason rather than with a 404. Per-holder
    rotation is `holder_credentials.rotate`.
    """
    group = next((g for g in CREDENTIAL_GROUPS if g["key"] == key), None)
    if group is None:
        raise ValueError(f"unknown credential: {key!r}")
    raise ValueError(group.get("manual_reason") or f"{group['label']} has no rotation API")
