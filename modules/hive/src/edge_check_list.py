"""The edge check's list follows a committed Mind rename.

The check for out-of-date copies — hook_drift in the edge repository
(hive-external-minds) — reads staged-hooks/targets.json, which spells each
Mind's folder out by hand. A rename on this site moves the Mind's folder in
the hive checkout and the list would still name the old one, so the check
reports the Mind's files as missing. That is what happened on 5 December
2026 when Torque was renamed to Torq and four rows had to be put right by
hand in a pull request.

This module is the rename's step that keeps that list true: it rewrites the
rows whose path places the Mind's folder under the hive folder the list
itself names (`hive_dir`) and whose host is this machine — the check reads
those rows here, so these are the rows this site's rename moves — and
commits the result in the edge working copy this install keeps, named by
`HIVE_EDGE_WORKING_COPY` as this container sees it. Unset, this install
keeps no working copy and a rename leaves the list alone, and says so on the
record, so an install that forgets the setting sees it there. A working copy
that is named and not there, a list that cannot be read, a list carrying
changes of its own, a working copy on a branch the check does not read, or a
commit that fails is said on the rename's record, never silent (feature
1093); a list whose step fails is left exactly as it is — a failed commit
puts the list back as it was, unless the commit in fact landed or the list
changed under it.

The check reads its list from one branch of the working copy —
`HIVE_EDGE_BRANCH`, master unless the install says otherwise — and so the
step commits there and nowhere else: a working copy sitting on another
branch, or on none, is refused before anything is written, and the refusal
is said plainly on the record. A commit on a branch the check does not read
would leave the list the check reads naming the old folder while the
rename's page said it was put right. Nothing here pushes: whether the
committed change must also reach the edge repository itself — pushed, or
opened as a pull request — is a question for Daniel, and until he answers
the change stands in the install's one working copy.

The hive-site container runs as root and the working copy is the operator's
own, owned by the host user: git is run as that user — `HOST_UID` and
`HOST_GID`, the capability install's own — and every file this step writes
is handed to that user before it replaces the list, so no root-owned file or
git object is left in the operator's repository for the operator's own later
commits to fail on.

A row naming the old folder that is not this machine's to rewrite — the
list does not place it under the hive folder here, or the check reads it on
another machine, where `~` and the variables mean that machine's own and
this side cannot judge the path — is another machine's copy of a Mind this
site's rename does not move, and the folder it names is still there: it is
left alone and named on the record. The rows of the minds Daniel set aside
(Hex, Arnold, Zach and Dragoman) name their own machines and are never
under this hive's folder, so they are never touched.

Two renames completing at the same moment share one list, so the whole
read-rewrite-commit of one runs under one lock before the next begins; the
list is also read a second time just before it is written, so a change made
while the step was running is not this step's to overwrite; and the commit
carries the text the step read and judged, hashed into a git object and
committed from a temporary index read from HEAD — the operator's own index
is never staged into — so a save made between that read and the commit, and
anything the operator stages meanwhile, are not carried in under the
rename's message, and a commit that died leaves no staging of the list
behind for a later rename to refuse as someone else's. A step that
wrote the list and died before committing it leaves the change uncommitted
in the working copy: a later run of the same rename finds it, sees it is
exactly this rename's rewrite of the committed list, and commits it, saying
so on the record. A stranded rewrite of an earlier rename of another Mind —
the same dead step, of a Mind this step is not about — is recognised only
when it is byte for byte what the rewrite would leave for some old and new
taken from the differing rows, and is committed too, said on the record; a
stranded rewrite no longer blocks a rename that has rows of its own to put
right either: it is committed first, as a commit of its own, and said on
the record. A change of any other shape — a label edited by hand, a folder
corrected by hand — is a change of someone's own, and blocks the step until
it is committed or discarded by hand, said. A commit killed at its timeout after it had been
made is read as the commit it is, not as a failure, and the list is not
written back over a commit the working copy already carries; a stale index
lock left by a git that did not finish is cleared, and the clearing said —
but a lock younger than a minute may be a git of the operator's own still
holding it, and is not removed: the step refuses and says so.

The list's shape is the edge repository's and its own check pins it —
`targets` a list of rows, each a dict, `hive_dir` the hive folder — and a
manifest of another shape is refused, never rewritten.
"""

from __future__ import annotations

import json
import os
import pwd
import re
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path

#: Where the edge repository's working copy is named, as this container sees
#: it. Unset means this install keeps none and a rename leaves the list
#: alone. The working copy is the edge repository's own checkout — the code
#: the edge minds run — and the check reads the list from it.
WORKING_COPY_ENV = "HIVE_EDGE_WORKING_COPY"

#: The branch of that working copy the check reads its list from. The step
#: commits there and nowhere else: a working copy on another branch, or on
#: none, is refused and said on the record, so the list is never committed on
#: a branch the check does not read (story 1056, review). Unset, master is
#: read.
BRANCH_ENV = "HIVE_EDGE_BRANCH"
DEFAULT_BRANCH = "master"

#: The list's place inside the working copy.
MANIFEST_PARTS = ("staged-hooks", "targets.json")

#: The list as one path, for the git commands that name it: a pathspec given
#: as two arguments would read `staged-hooks` and `targets.json` as two
#: paths, and the check's own list is one file.
MANIFEST = "/".join(MANIFEST_PARTS)

#: How the working copy's commit names itself. The commit is the console's
#: own, made on the install's working copy, and says what it is.
COMMITTER_NAME = "Hive console"
COMMITTER_EMAIL = "console@hive"

#: A git command here is a local read or a commit of one file; a host that
#: hangs must not hold a rename that has already finished.
_GIT_TIMEOUT = 30

#: One list, one step at a time: two renames of different Minds complete
#: back to back on this site, and each step reads the list, rewrites its own
#: rows and commits. Without the lock the second step can read a clean list,
#: have the first step commit, and then write its stale rewrite over the
#: first step's committed fix — both records saying "updated" while the list
#: names the old folder again. The lock is this site's own: one console
#: process runs the renames, and the git commands it makes are the working
#: copy's own.
_UPDATE_LOCK = threading.Lock()


def _stopless(text: str) -> str:
    """`text` with the full stops and whitespace that end it taken off, for
    a join that puts one back — the record's own rule (story 1089). A full
    stop that ends a path is the path's own and stays with it."""
    text = str(text).strip()
    if re.search(r"/\S*[.．。]\Z", text):
        return re.sub(r"[.．。]+\Z", ".", text)
    return re.sub(r"[.．。\s]+\Z", "", text)


def _join(*fragments: str) -> str:
    """The fragments as one passage of sentences: each ends with exactly one
    full stop and the passage ends without one, for the record's join to put
    back."""
    return ". ".join(stopless for stopless in (_stopless(fragment) for fragment in fragments)
                     if stopless)


def _why(exc: BaseException) -> str:
    """Why something failed, in the text a person can read; the stops that
    end it are taken off, and a failure with no text of its own says its
    type."""
    text = _stopless(str(exc))
    return text or type(exc).__name__


def _expanded(value: str) -> str:
    """`value` with `~` and `$VAR` expanded the way the check's own reader
    expands them, so the manifest's hive folder and a row's path are
    compared as one machine sees them."""
    return os.path.expandvars(os.path.expanduser(value))


def _under_hive(path: str, hive_expanded: str) -> bool:
    """Whether a row's path sits under the manifest's own hive folder, read
    the way the check's own reader reads it: `~` and `$VAR` expanded. The
    expanded form subsumes the as-written one — a variable name cannot cross
    the `/` that joins the hive folder to the rest of a row's path, so a row
    that matches as written matches expanded too — and the two forms agree
    whenever the manifest and its rows were written alike, which is how the
    list is kept."""
    expanded = _expanded(path)
    return expanded == hive_expanded or expanded.startswith(hive_expanded + "/")


def _host_is_local(row: dict) -> bool:
    """Whether the check reads the row on this machine. The check's own
    reader expands a row's host and a local row's path here, and keeps a
    remote row's `~` for the remote shell to expand for its own user; a row
    whose host is a variable or another machine's name is read there, where
    `~` and the variables mean that machine's own, and this side cannot
    judge its path. Only a row the check reads here is this site's to
    rewrite: a row under this hive's folder on another machine's host is
    that machine's copy of the hive, and this site's rename does not move
    it."""
    host = row.get("host", "local")
    return ("" if host is None else str(host)).strip() in ("local", "")


def _names_folder(path: str, folder: str) -> bool:
    """Whether a path spells a Mind's folder as a path segment: a `minds`
    component followed by `folder`. A folder that merely contains the name
    as a substring — `torque_backup` beside `torque` — is another folder's,
    and is not matched."""
    parts = path.split("/")
    return any(parts[i] == "minds" and i + 1 < len(parts) and parts[i + 1] == folder
               for i in range(len(parts)))


def _rename_segment(path: str, old: str, new: str) -> str | None:
    """The path with the Mind's folder segment renamed, kept as it was
    written; None when the path holds no `minds/<old>` segment to rename."""
    parts = path.split("/")
    for i, part in enumerate(parts):
        if part == "minds" and i + 1 < len(parts) and parts[i + 1] == old:
            parts[i + 1] = new
            return "/".join(parts)
    return None


def rewrite(text: str, old: str, new: str) -> tuple[str, int, list[str], str]:
    """The manifest with every row of this hive's renamed Mind put right.

    Returns the rewritten manifest text, the number of rows it changed, the
    rows left naming the old Mind that are not this machine's to rewrite,
    and "" or the plain words of a manifest this does not rewrite. The text
    is the same JSON at the same shape — two-space indent, one trailing
    newline — so a commit in the working copy carries the rows and nothing
    else: every row's other fields and every other top-level key of the
    manifest are the same they were.

    A row changes where the list places its path under the manifest's own
    `hive_dir` — the folder this site's rename moves a Mind in — the row is
    one the check reads on this machine, and the row names the old Mind's
    folder: the segment is renamed, and the row's label with it when the
    label names the old Mind, so the check's report calls the Mind by its
    new name. A row already placing the Mind under the new folder carries a
    label of the old Mind only when the list was put half right; its label
    is renamed too. Every other row is left alone: a row naming the old
    folder outside the hive folder, or under it on another machine's host,
    is another machine's copy whose folder this rename does not move, and
    is returned for the record to name.
    """
    try:
        manifest = json.loads(text)
    except ValueError as exc:
        return text, 0, [], f"the list could not be read as JSON ({_why(exc)})"
    if not isinstance(manifest, dict):
        return text, 0, [], "the list is not the shape the check reads: it is not a JSON object"
    targets = manifest.get("targets")
    hive = manifest.get("hive_dir")
    if not isinstance(targets, list) or not all(isinstance(row, dict) for row in targets):
        return text, 0, [], "the list is not the shape the check reads: targets is not a list of rows"
    if not isinstance(hive, str):
        hive = ""
    hive = hive.strip().rstrip("/")
    if not hive:
        return text, 0, [], ("the list names no hive folder (hive_dir), so a row naming a Mind's "
                             "folder cannot be told from another machine's copy")
    hive_expanded = _expanded(hive)
    changed = 0
    left_alone: list[str] = []
    for row in targets:
        path = row.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        label = str(row.get("mind", "")).strip()
        if _under_hive(path, hive_expanded) and _host_is_local(row):
            renamed = _rename_segment(path, old, new)
            if renamed is not None:
                row["path"] = renamed
                changed += 1
                if label.lower() == old.lower():
                    row["mind"] = new.upper()
            elif _names_folder(path, new) and label.lower() == old.lower():
                # The path was already put right; a label of the old Mind is
                # all that is left of the old name.
                row["mind"] = new.upper()
                changed += 1
        elif _names_folder(path, old) or label.lower() == old.lower():
            left_alone.append(path)
    return json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", changed, left_alone, ""


def _host_identity() -> tuple[int, int] | None:
    """The host user's uid and gid, when this console runs as root over the
    operator's own checkout: the uid git is run as, and the uid every file
    this step writes is handed to. The hive-site container runs as root and
    the working copy is the operator's own, owned by the host user — git
    refuses every command in a repository owned by another user, and a file
    left root-owned there would make the operator's own later commits unable
    to write into it. HOST_UID and HOST_GID are the capability install's own
    (compose passes them); None when this process is not root — the suite and
    a developer's own run act as the owner of their own checkout — or when
    the host user is named as root."""
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None or geteuid() != 0:
        return None
    try:
        uid = int(os.getenv("HOST_UID", "").strip())
        gid = int(os.getenv("HOST_GID", "").strip())
    except ValueError:
        return None
    if uid == 0:
        return None
    return uid, gid


def _host_home_env(uid: int) -> dict[str, str]:
    """The environment a git run as the host user gets: that user's own home
    when the container can look it up, and no home at all when it cannot —
    git reads no global config without one and works, while root's home is
    not readable by the host user."""
    env = dict(os.environ)
    try:
        env["HOME"] = pwd.getpwuid(uid).pw_dir
    except KeyError:
        env.pop("HOME", None)
    return env


def _git(root: Path, *args: str, input: str | None = None,
         env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """One git command in the working copy. A git that is not there, or a
    command that hangs, raises: the caller says it in the record. Run as the
    host user when this console runs as root over the operator's own
    checkout, so git's own ownership rule is met and the git objects the
    commit makes are the operator's own (_host_identity) — with that user's
    groups and none of root's extra ones, so the operator's repository hooks
    never run under the console's supplementary groups (story 1056 review,
    nit). `env_extra` is merged into the environment the git runs in: the
    step's temporary index names itself this way, and nothing else is read
    from or written to it by the caller."""
    identity = _host_identity()
    as_host = ({} if identity is None
               else {"user": identity[0], "group": identity[1], "extra_groups": []})
    env = None if identity is None else _host_home_env(identity[0])
    if env_extra:
        if env is None:
            env = dict(os.environ)
        env.update(env_extra)
    return subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True, timeout=_GIT_TIMEOUT,
                          env=env, input=input, **as_host)


def _git_reason(done: subprocess.CompletedProcess) -> str:
    """What a failed git command said, in the one line a record can carry."""
    text = (done.stderr or done.stdout or "").strip()
    if not text:
        return f"git exited {done.returncode}"
    return _stopless(text.splitlines()[0])


def _write_list(manifest: Path, text: str) -> str:
    """The list replaced atomically through a temporary file, which is never
    left behind, carrying the list's own mode across the replace. When this
    console runs as root the temporary file is handed to the host user before
    it replaces the list, so nothing root-owned is left in the operator's own
    checkout; a hand-back that fails fails the write, said in the record,
    rather than leaving the operator's repository unable to take the
    operator's own next commit. "" or the plain words of a write that failed."""
    temporary = manifest.with_name(manifest.name + ".tmp")
    identity = _host_identity()
    try:
        try:
            mode = manifest.stat().st_mode
        except OSError:
            mode = None
        temporary.write_text(text)
        if mode is not None:
            os.chmod(temporary, stat.S_IMODE(mode))
        if identity is not None:
            os.chown(temporary, identity[0], identity[1])
        os.replace(temporary, manifest)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            return (f"the list could not be written to {manifest} ({_why(exc)}), and the "
                    f"temporary file {temporary} could not be removed")
        return f"the list could not be written to {manifest} ({_why(exc)})"
    return ""


def _rename_commit_message(old: str, new: str, operation_id: str) -> str:
    """How the working copy's commit names itself: the console's own commit,
    of the one file, for this rename."""
    message = f"the edge check's list follows the Mind rename {old} -> {new}"
    if operation_id:
        message += f" (operation {operation_id})"
    return message


def _head_entry_mode(root: Path) -> str:
    """The list's mode as HEAD holds it, so the commit carries the mode the
    file has in the repository and not the mode the file on disk wears
    (story 1056 re-review, nit 3: with core.fileMode=false an exec bit on
    disk made the commit record 100755 where HEAD held 100644). The ordinary
    100644 when HEAD holds no entry for the list."""
    try:
        done = _git(root, "ls-tree", "HEAD", "--", MANIFEST)
    except (OSError, subprocess.TimeoutExpired):
        return "100644"
    if done.returncode != 0 or not done.stdout.strip():
        return "100644"
    return done.stdout.split()[0]


def _temporary_index() -> tuple[str, str]:
    """The file a temporary git index is made at: the step's own commit reads
    HEAD into it and writes the list's entry into it, so the operator's own
    index is never staged into and never carries the step's staging
    (story 1056 re-review, minors 6 and 8). When this console runs as root
    over the operator's own checkout the file is handed to the host user
    before any git reads it — the git run as that user must be able to read
    and write it. The path and the plain words of a temporary index that
    could not be made."""
    try:
        handle, name = tempfile.mkstemp(prefix="hive-edge-index-")
    except OSError as exc:
        return "", f"the step's temporary git index could not be made ({_why(exc)})"
    os.close(handle)
    identity = _host_identity()
    if identity is not None:
        try:
            os.chown(name, identity[0], identity[1])
        except OSError as exc:
            try:
                os.unlink(name)
            except OSError:
                pass
            return "", (f"the step's temporary git index could not be handed to the host "
                        f"user ({_why(exc)})")
    return name, ""


def _sync_list_index_entry(root: Path) -> str:
    """The list's index entry put in step with HEAD: `git reset -- <path>`
    takes the entry from what HEAD holds, so after the step's commit landed
    it is the entry the commit made, and the working copy's status reads
    clean for the list. "" when the entry is in step; the plain words when it
    could not be."""
    try:
        done = _git(root, "reset", "-q", "--", MANIFEST)
    except (OSError, subprocess.TimeoutExpired):
        return "git could not be run to put the list's index entry in step with the commit"
    if done.returncode != 0:
        return f"git could not put the list's index entry in step with the commit ({_git_reason(done)})"
    return ""


def _commit_list(root: Path, message: str, text: str) -> tuple[str | None, str]:
    """The one file's commit of `text` in the working copy, under the message
    this step's commit names itself, made without the operator's index: the
    text is hashed into a git object, a temporary index read from HEAD
    carries it as the list's own entry at the mode HEAD holds, the commit is
    made from that index's tree, and the branch moves against the HEAD it was
    read from. Two things follow (story 1056 re-review, minors 6 and 8):
    nothing the operator stages between this step's read and the commit rides
    in under this step's message, and the step never stages into the
    operator's index at all, so a commit killed at its timeout or a process
    that dies before the branch moves leaves no staging of the list behind
    for a later rename to refuse as someone else's. The commit carries the
    text hashed here, not the file read back when the commit runs (story
    1056 review, minor 3). None and the plain reason when it could not run or
    failed; "ok" when the working copy carries it — with the plain words of a
    follow-up that failed when the commit was made but the working copy's own
    index entry for the list could not be put in step with it."""
    try:
        blob = _git(root, "hash-object", "-w", "--stdin", input=text)
        if blob.returncode != 0:
            return None, f"the commit failed ({_git_reason(blob)})"
        head = _git(root, "rev-parse", "HEAD")
        if head.returncode != 0:
            return None, f"the commit failed ({_git_reason(head)})"
        temporary, temp_why = _temporary_index()
        if not temporary:
            return None, f"the commit failed ({temp_why})"
        try:
            index = {"GIT_INDEX_FILE": temporary}
            read = _git(root, "read-tree", "HEAD", env_extra=index)
            if read.returncode != 0:
                return None, f"the commit failed ({_git_reason(read)})"
            staged = _git(root, "update-index", "--cacheinfo",
                          f"{_head_entry_mode(root)},{blob.stdout.strip()},{MANIFEST}",
                          env_extra=index)
            if staged.returncode != 0:
                return None, f"the commit failed ({_git_reason(staged)})"
            tree = _git(root, "write-tree", env_extra=index)
            if tree.returncode != 0:
                return None, f"the commit failed ({_git_reason(tree)})"
            made = _git(root, "-c", f"user.name={COMMITTER_NAME}",
                        "-c", f"user.email={COMMITTER_EMAIL}",
                        "commit-tree", tree.stdout.strip(), "-p", head.stdout.strip(),
                        "-m", message)
            if made.returncode != 0:
                return None, f"the commit failed ({_git_reason(made)})"
            moved = _git(root, "update-ref", "HEAD", made.stdout.strip(), head.stdout.strip())
            if moved.returncode != 0:
                return None, f"the commit failed ({_git_reason(moved)})"
        finally:
            try:
                Path(temporary).unlink()
            except OSError:
                pass
        synced = _sync_list_index_entry(root)
        if synced:
            return "ok", (f"the commit was made, but the working copy's index entry for the "
                          f"list could not be put in step with it ({synced})")
        return "ok", ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        # The operator's index was never staged into, so a git killed here
        # leaves nothing of this step's to put back.
        return None, f"git could not be run ({_why(exc)})"


#: How long a git index lock must have stood still before it is called stale
#: and cleared. A git writing an index holds the lock the milliseconds the
#: write takes, and a commit waiting in an editor does not hold it at all
#: (checked on git 2.43); a lock that has stood still for a minute may still
#: be a hook of the operator's own commit running, but one older than that
#: with its git dead is the dead step this clearing exists for. A younger
#: lock is not removed: the operator's own working copy can hold it while a
#: git of theirs runs, and deleting a live lock makes that git's own commit
#: fail (story 1056 review, minor 4).
_STALE_INDEX_LOCK_SECONDS = 60.0


def _clear_stale_index_lock(root: Path, now: float | None = None) -> tuple[str, str]:
    """The working copy's index lock judged, and when stale cleared. A git
    killed before it finished can leave its index lock behind, and every
    commit in the working copy then fails on it until someone removes it by
    hand — one dead git would block every later rename. A lock that has stood
    still for at least `_STALE_INDEX_LOCK_SECONDS` is a dead one: cleared,
    and the clearing said on the record. A younger lock may be held by a git
    still running — the operator's own commit, a hook it is running — and is
    not this step's to remove: the lock stands, the step refuses, and the
    refusal is said. Returns (note, refusal): the clearing's words and the
    refusal's, one of them empty; both empty when there was no lock."""
    lock = root / ".git" / "index.lock"
    if not lock.exists():
        return "", ""
    try:
        stamp = lock.stat().st_mtime
    except OSError as exc:
        return "", ("The edge check's list was not updated: a git index lock was found in the "
                    f"working copy and could not be read ({_why(exc)}), so it was not removed "
                    f"and nothing was written")
    if now is None:
        now = time.time()
    if now - stamp < _STALE_INDEX_LOCK_SECONDS:
        return "", ("The edge check's list was not updated: the working copy's git index is "
                    "locked by a git that may still be holding it (the lock file is younger "
                    f"than {_STALE_INDEX_LOCK_SECONDS:.0f} seconds), so it was not removed and "
                    "nothing was written")
    try:
        lock.unlink()
    except OSError as exc:
        return "", ("The edge check's list was not updated: a stale git index lock was found "
                    f"in the working copy and could not be removed ({_why(exc)}), so the "
                    f"working copy stands as it is")
    return "a stale git index lock left by a git that did not finish was cleared", ""


def _commit_state_after_failure(root: Path, head_before: subprocess.CompletedProcess | None,
                                rewritten: str) -> str:
    """What a failed commit left behind, judged from the working copy itself:
    "landed" when the commit this step could not read was made anyway and the
    working copy carries this step's list as a commit — a git killed at its
    timeout may have made it before its report was lost; "moved" when HEAD
    moved under the failed commit without carrying this step's list; and ""
    when the commit did not land and HEAD stands as it was. A git that cannot
    be read here answers "" and the caller falls to the restore it was going
    to do."""
    if head_before is None or head_before.returncode != 0:
        return ""
    try:
        head_after = _git(root, "rev-parse", "HEAD")
        if head_after.returncode != 0 or head_after.stdout.strip() == head_before.stdout.strip():
            return ""
        landed = _git(root, "show", f"HEAD:{MANIFEST}")
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if landed.returncode == 0 and landed.stdout == rewritten:
        return "landed"
    return "moved"


def _folder_segment(path: str) -> str | None:
    """The Mind folder segment of a path — the segment following a `minds`
    component — or None when the path holds no such segment."""
    parts = path.split("/")
    for i, part in enumerate(parts):
        if part == "minds" and i + 1 < len(parts):
            return parts[i + 1]
    return None


def _is_stranded_rewrite(head_text: str, dirty_text: str) -> bool:
    """Whether the uncommitted change to the list is exactly what a rewrite
    leaves — a stranded rewrite of an earlier rename of any Mind, the change
    a step that died before committing left behind. The change is accepted
    only when it is byte for byte what `rewrite` would produce for some old
    and new taken from the differing rows — every local hive row of that old
    Mind renamed, labels only from the old to the new in upper case, and
    nothing else: the old and new names come from the differing rows
    themselves, the folder segment and the label of each side of every row
    that differs. A change of any other shape — a label edited on a Mind the
    rewrite does not rename, a folder corrected by hand, a row added or
    removed, another field of a row touched, a row outside this hive's folder
    or read on another machine's host renamed — is a change of someone's own,
    and is never this step's to commit (story 1056 review, major 2: the old
    check accepted any label change on a local hive row and any one folder
    segment moved, so an operator's own half-finished edit of the list was
    committed on master under the console's message)."""
    if dirty_text == head_text:
        return False
    try:
        head = json.loads(head_text)
        dirty = json.loads(dirty_text)
    except ValueError:
        return False
    if not isinstance(head, dict) or not isinstance(dirty, dict) or set(head) != set(dirty):
        return False
    head_rows = head.get("targets")
    dirty_rows = dirty.get("targets")
    if not isinstance(head_rows, list) or not isinstance(dirty_rows, list):
        return False
    if len(head_rows) != len(dirty_rows):
        return False
    olds: set[str] = set()
    news: set[str] = set()
    for head_row, dirty_row in zip(head_rows, dirty_rows):
        if head_row == dirty_row or not isinstance(head_row, dict) or not isinstance(dirty_row, dict):
            continue
        for row, names in ((head_row, olds), (dirty_row, news)):
            path = row.get("path")
            if isinstance(path, str):
                segment = _folder_segment(path)
                if segment:
                    names.add(segment)
            label = row.get("mind")
            if isinstance(label, str) and label.strip():
                names.add(label.strip())
    for old in olds:
        for new in news:
            # A Mind is never renamed to its own case variant: the pairs
            # whose old and new are the same name in another case are not
            # renames, however the change between them would read (a label
            # merely re-cased on a row whose path did not move is the
            # operator's own edit, not the rewrite's half-right branch).
            if old.lower() == new.lower():
                continue
            rewritten, changed, _, refusal = rewrite(head_text, old, new)
            if refusal == "" and changed > 0 and rewritten == dirty_text:
                return True
    return False


def _branch_word(current: str | None) -> str:
    """How the working copy's branch state is said in a record's sentence."""
    return "is not on a branch" if current is None else f"is on branch {current}"


#: What the working copy's git state reads say when a read that must work did
#: not: a status that exits nonzero says nothing about whether the list is
#: clean, and reading it as clean would write a list carrying someone's own
#: changes.
_STATE_UNREADABLE = ("The edge check's list was not updated: the working copy's git state could "
                     "not be read ({})")

#: What every refusal of a list carrying changes of its own says, and the one
#: thing that puts it right: the record must never leave a person to guess
#: why the list stands as it does.
_OWN_CHANGES = ("The edge check's list was not updated: the list in the edge working copy "
                "carries changes of its own and was left as they are; they must be committed "
                "or discarded there before the list can be updated again")


def update(old: str, new: str, operation_id: str = "") -> tuple[str, str]:
    """The working copy's list follows the committed rename `old` -> `new`.

    Returns the state and the plain sentence the record must carry. The
    states: "off" when this install names no edge working copy — said, so a
    forgotten setting is visible on the record; "nothing" when the list had
    no row to put right; "updated" when it names the new folder and the
    working copy carries the commit; "not-updated" with the reason when
    nothing could be done — the working copy on a branch the check does not
    read, a list carrying changes of its own, a commit that failed; and
    "updated-uncommitted" when the list names the new folder but the working
    copy could not carry the commit. A clean "nothing" or "updated" carries
    no sentence; every other state, "off" included, carries one, never
    silent (feature 1093).
    The whole of one step runs under one lock, so two renames completing at
    the same moment cannot write the list over each other.
    """
    with _UPDATE_LOCK:
        return _update(old, new, operation_id)


def _update(old: str, new: str, operation_id: str = "") -> tuple[str, str]:
    copy = os.getenv(WORKING_COPY_ENV, "").strip()
    if not copy:
        # Unset is documented as "leave the list alone" — and said, so an
        # install that forgets the setting sees on the record that the list
        # was not followed (story 1056 review, minor 2).
        return ("off",
                "The edge check's list was not followed: this install names no edge working "
                f"copy ({WORKING_COPY_ENV} is unset), so the list was left naming the old "
                f"folder")
    root = Path(copy)
    if not root.exists():
        return ("not-updated",
                f"The edge check's list was not updated: the edge working copy named by "
                f"{WORKING_COPY_ENV} ({root}) is not there")
    if not root.is_dir():
        return ("not-updated",
                f"The edge check's list was not updated: the edge working copy named by "
                f"{WORKING_COPY_ENV} ({root}) is not a directory")
    manifest = root.joinpath(*MANIFEST_PARTS)
    try:
        text = manifest.read_text()
    except (OSError, ValueError) as exc:
        return ("not-updated",
                f"The edge check's list was not updated: the list at {manifest} could not be "
                f"read ({_why(exc)})")
    rewritten, changed, left_alone, refusal = rewrite(text, old, new)
    if refusal:
        return "not-updated", f"The edge check's list was not updated: {refusal}"
    alone = ""
    if left_alone:
        alone = ("These rows name the old folder but are not this machine's to rewrite — the "
                 "list does not place them under the hive folder here, or the check reads them "
                 "on another machine — so they were left alone: " + ", ".join(left_alone))

    git = root / ".git"
    if git.exists():
        try:
            dirty = _git(root, "status", "--porcelain", "--", MANIFEST)
            staged = _git(root, "status", "--porcelain")
            branch = _git(root, "symbolic-ref", "--quiet", "HEAD")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ("not-updated",
                    f"The edge check's list was not updated: the working copy's git state could "
                    f"not be read ({_why(exc)})")
        if dirty.returncode != 0 or staged.returncode != 0:
            bad = dirty if dirty.returncode != 0 else staged
            return "not-updated", _STATE_UNREADABLE.format(_git_reason(bad))
        if branch.returncode not in (0, 1):
            # 0: on a branch. 1: not on one, a state the step refuses and
            # says. Anything else is a git that could not read the state.
            return "not-updated", _STATE_UNREADABLE.format(_git_reason(branch))
        dirty_lines = [line for line in dirty.stdout.splitlines() if line.strip()]
        if dirty_lines and all(line.startswith("??") for line in dirty_lines):
            return ("not-updated",
                    "The edge check's list was not updated: the list is not tracked in the "
                    "edge working copy's git checkout and was left as it is")
        own_changes = bool(dirty_lines)
        staged_others = [line for line in staged.stdout.splitlines()
                         if line and line[0] not in (" ", "?")]
        # The branch the check reads its list from (story 1056 review,
        # major): the step commits there and nowhere else. A working copy on
        # another branch, or on none, is refused before anything is written:
        # a commit on a branch the check does not read leaves the list the
        # check reads naming the old folder while the record says it was put
        # right. Whether the change must also reach the edge repository
        # itself is Daniel's question; nothing here pushes.
        expected = os.getenv(BRANCH_ENV, "").strip() or DEFAULT_BRANCH
        current = branch.stdout.strip() if branch.returncode == 0 else None
        if current is not None and current.startswith("refs/heads/"):
            current = current[len("refs/heads/"):]
        on_expected = current == expected

        if not changed:
            if not own_changes:
                return "nothing", alone
            # The commit is made without the operator's index, but a working
            # copy carrying staged work is still refused before anything is
            # written: the list and the index stand clean for the step to own
            # what it writes, and staged work of anyone's is theirs to put
            # right.
            if staged_others:
                return ("not-updated",
                        "The edge check's list was not updated: the edge working copy carries "
                        "changes staged for commit and was left as they are")
            # The list carries an uncommitted change. If it is exactly this
            # rename's rewrite of the committed list, a step before this one
            # wrote it and did not live to commit it: finish that step here,
            # and say the list carried the change it committed.
            head = _git(root, "show", f"HEAD:{MANIFEST}")
            if head.returncode != 0:
                return ("not-updated",
                        f"The edge check's list was not updated: the list in the edge working "
                        f"copy carries an uncommitted change and the committed list could not "
                        f"be read ({_git_reason(head)}), so it was left as it is")
            head_rewritten, head_changed, _, head_refusal = rewrite(head.stdout, old, new)
            if head_refusal == "" and head_changed > 0 and head_rewritten == text:
                if not on_expected:
                    return ("not-updated", _join(
                        "The edge check's list was not updated: the list carried this "
                        "rename's own change uncommitted, from a step that did not finish",
                        f"but the edge working copy {_branch_word(current)}, not the branch "
                        f"the check reads ({expected}), so the change was not committed here "
                        f"and the list stands uncommitted", alone))
                lock_note, lock_refusal = _clear_stale_index_lock(root)
                if lock_refusal:
                    return "not-updated", lock_refusal
                state, why = _commit_list(root, _rename_commit_message(old, new, operation_id), text)
                if state is None:
                    return ("not-updated",
                            f"The edge check's list was not updated: the list carried this "
                            f"rename's own change uncommitted from a step that did not finish, "
                            f"and {why}, so it stands uncommitted and was left as it is")
                return "updated", _join(
                    "The list carried this rename's own change uncommitted, from a step that "
                    "did not finish, and this run committed it", lock_note, why, alone)
            # Not this rename's own change. If it is nonetheless the shape of
            # a rewrite — a stranded rewrite of an earlier rename of another
            # Mind, the change a dead step left uncommitted — it blocks every
            # later rename until someone commits or discards it by hand; this
            # run commits it, says what it committed, and the record carries
            # both. A change of any other shape is a change of someone's own
            # and is left as it is.
            if _is_stranded_rewrite(head.stdout, text):
                if not on_expected:
                    return ("not-updated", _join(
                        "The edge check's list was not updated: the list carried a stranded "
                        "rewrite from an earlier Mind rename",
                        f"but the edge working copy {_branch_word(current)}, not the branch "
                        f"the check reads ({expected}), so it was not committed here", alone))
                lock_note, lock_refusal = _clear_stale_index_lock(root)
                if lock_refusal:
                    return "not-updated", lock_refusal
                message = "the edge check's list carries a stranded rewrite from an earlier Mind rename"
                if operation_id:
                    message += f" (operation {operation_id})"
                state, why = _commit_list(root, message, text)
                if state is None:
                    return ("not-updated",
                            f"The edge check's list was not updated: the list carried a "
                            f"stranded rewrite from an earlier Mind rename and {why}, so it "
                            f"stands uncommitted and was left as it is")
                return "nothing", _join(
                    "The edge check's list carried a stranded rewrite from an earlier Mind "
                    "rename and this run committed it; this rename had no row of its own to "
                    "put right", lock_note, why, alone)
            return "not-updated", _OWN_CHANGES
        # The list has rows to put right. A list carrying an uncommitted
        # change is put right first when it is a stranded rewrite of an
        # earlier rename: it is committed as a commit of its own, said on the
        # record, and this rename's own rows are put right after it — a
        # stranded rewrite no longer blocks every rename that has rows of its
        # own (story 1056 review, minor 1). A change of any other shape is a
        # change of someone's own, and blocks the step until it is committed
        # or discarded by hand.
        stranded_note = ""
        lock_notes: list[str] = []
        if own_changes:
            head = _git(root, "show", f"HEAD:{MANIFEST}")
            if head.returncode != 0:
                return ("not-updated",
                        f"The edge check's list was not updated: the list in the edge working "
                        f"copy carries an uncommitted change and the committed list could not "
                        f"be read ({_git_reason(head)}), so it was left as it is")
            if not _is_stranded_rewrite(head.stdout, text):
                return "not-updated", _OWN_CHANGES
            if staged_others:
                return ("not-updated",
                        "The edge check's list was not updated: the edge working copy carries "
                        "changes staged for commit and was left as they are")
            if not on_expected:
                return ("not-updated", _join(
                    "The edge check's list was not updated: the list carried a stranded "
                    "rewrite from an earlier Mind rename, and this rename has rows of its own "
                    "to put right",
                    f"but the edge working copy {_branch_word(current)}, not the branch "
                    f"the check reads ({expected}), so nothing was committed and the list "
                    f"was left as it is", alone))
            stale_note, lock_refusal = _clear_stale_index_lock(root)
            if lock_refusal:
                return "not-updated", lock_refusal
            if stale_note:
                lock_notes.append(stale_note)
            message = "the edge check's list carries a stranded rewrite from an earlier Mind rename"
            if operation_id:
                message += f" (operation {operation_id})"
            state, why = _commit_list(root, message, text)
            if state is None:
                return ("not-updated",
                        f"The edge check's list was not updated: the list carried a stranded "
                        f"rewrite from an earlier Mind rename and {why}, so it stands "
                        f"uncommitted and this rename's rows were left as they are")
            stranded_note = _join(
                "The edge check's list carried a stranded rewrite from an earlier Mind rename "
                "and this run committed it", why)
        if staged_others:
            return ("not-updated",
                    "The edge check's list was not updated: the edge working copy carries "
                    "changes staged for commit and was left as they are")
        if not on_expected:
            return ("not-updated",
                    f"The edge check's list was not updated: the edge working copy "
                    f"{_branch_word(current)}, but the check reads its list from branch "
                    f"{expected}, so nothing was written and the list was left naming the old "
                    f"folder; the working copy must be put on {expected} before the list can "
                    f"be updated")
        # The list must still be the text this step read: a change made while
        # the step was running is not this step's to overwrite.
        try:
            current_text = manifest.read_text()
        except OSError:
            current_text = None
        if current_text != text:
            return ("not-updated",
                    "The edge check's list was not updated: the list changed while this step "
                    "was running and was left as it is")
        # The index lock is judged before the list is written: a lock a git
        # may still be holding is not removed, and nothing is written while
        # one stands.
        stale_note, lock_refusal = _clear_stale_index_lock(root)
        if lock_refusal:
            return "not-updated", lock_refusal
        if stale_note:
            lock_notes.append(stale_note)
        written = _write_list(manifest, rewritten)
        if written:
            return "not-updated", f"The edge check's list was not updated: {written}"
        try:
            head_before = _git(root, "rev-parse", "HEAD")
        except (OSError, subprocess.TimeoutExpired):
            head_before = None
        # The commit carries the text this step judged and wrote, hashed
        # from memory: a save to the list made after that write is not
        # carried in under this rename's message.
        state, why = _commit_list(root, _rename_commit_message(old, new, operation_id), rewritten)
        if state is None:
            # A commit that failed leaves the list not as it was unless it is
            # put back — and only then: a git killed at its timeout may have
            # made the commit before its report was lost, HEAD may have moved
            # under the failure, and a list another hand has changed since
            # this step wrote it is not this step's to write back over.
            after = _commit_state_after_failure(root, head_before, rewritten)
            if after == "landed":
                return "updated", _join(
                    "The edge check's list now names the new folder: the commit was made in "
                    "the working copy, but git's report of it did not come back",
                    stranded_note, *lock_notes, alone)
            if after == "moved":
                return ("not-updated",
                        f"The edge check's list was not updated: {why}, and the working copy's "
                        f"HEAD moved under the failed commit without carrying this step's "
                        f"list, so the list was left as it stands")
            try:
                after_write = manifest.read_text()
            except OSError:
                after_write = None
            if after_write is not None and after_write != rewritten:
                return ("not-updated",
                        f"The edge check's list was not updated: {why}, and the list changed "
                        f"after this step wrote it, so it was left as it now stands")
            restored = _write_list(manifest, text)
            if restored:
                return ("not-updated",
                        f"The edge check's list was not updated: {why}, and the list could not "
                        f"be put back ({restored})")
            return ("not-updated", _join(
                f"The edge check's list was not updated: {why}, so the list was put back "
                f"exactly as it is", stranded_note, *lock_notes))
        return "updated", _join(alone, stranded_note, *lock_notes, why)

    # No git checkout: the check reads the file, not the commit, so the list
    # can still be put right on disk — but nothing can commit it.
    if not changed:
        return "nothing", alone
    written = _write_list(manifest, rewritten)
    if written:
        return "not-updated", f"The edge check's list was not updated: {written}"
    return ("updated-uncommitted", _join(
        "The edge check's list now names the new folder, but the working copy is not a git "
        "checkout, so the change was not committed", alone))