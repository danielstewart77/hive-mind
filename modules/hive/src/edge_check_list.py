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
keeps no working copy and a rename leaves the list alone. A working copy
that is named and not there, a list that cannot be read, a list carrying
changes of its own, or a commit that fails is said on the rename's record,
never silent (feature 1093); a list whose step fails is left exactly as it
is — a failed commit puts the list back as it was.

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
while the step was running is not this step's to overwrite. A step that
wrote the list and died before committing it leaves the change uncommitted
in the working copy: a later run of the same rename finds it, sees it is
exactly this rename's rewrite of the committed list, and commits it, saying
so on the record.

The list's shape is the edge repository's and its own check pins it —
`targets` a list of rows, each a dict, `hive_dir` the hive folder — and a
manifest of another shape is refused, never rewritten.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path

#: Where the edge repository's working copy is named, as this container sees
#: it. Unset means this install keeps none and a rename leaves the list
#: alone. The working copy is the edge repository's own checkout — the code
#: the edge minds run — and the check reads the list from it.
WORKING_COPY_ENV = "HIVE_EDGE_WORKING_COPY"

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


def _under_hive(path: str, hive: str, hive_expanded: str) -> bool:
    """Whether a row's path sits under the manifest's own hive folder, read
    both expanded and as written: the two forms agree whenever the manifest
    and its rows were written alike, which is how the list is kept."""
    expanded = _expanded(path)
    if expanded == hive_expanded or expanded.startswith(hive_expanded + "/"):
        return True
    return path == hive or path.startswith(hive + "/")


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
        if _under_hive(path, hive, hive_expanded) and _host_is_local(row):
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


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    """One git command in the working copy. A git that is not there, or a
    command that hangs, raises: the caller says it in the record."""
    return subprocess.run(["git", "-C", str(root), *args],
                          capture_output=True, text=True, timeout=_GIT_TIMEOUT)


def _git_reason(done: subprocess.CompletedProcess) -> str:
    """What a failed git command said, in the one line a record can carry."""
    text = (done.stderr or done.stdout or "").strip()
    if not text:
        return f"git exited {done.returncode}"
    return _stopless(text.splitlines()[0])


def _write_list(manifest: Path, text: str) -> str:
    """The list replaced atomically through a temporary file, which is never
    left behind. "" or the plain words of a write that failed."""
    temporary = manifest.with_name(manifest.name + ".tmp")
    try:
        temporary.write_text(text)
        os.replace(temporary, manifest)
    except OSError as exc:
        try:
            temporary.unlink()
        except OSError:
            return (f"the list could not be written to {manifest} ({_why(exc)}), and the "
                    f"temporary file {temporary} could not be removed")
        return f"the list could not be written to {manifest} ({_why(exc)})"
    return ""


def _commit_list(root: Path, old: str, new: str, operation_id: str) -> tuple[str | None, str]:
    """The one file's commit in the working copy. None and the plain reason
    when it could not run or failed; "ok" when the working copy carries it."""
    message = f"the edge check's list follows the Mind rename {old} -> {new}"
    if operation_id:
        message += f" (operation {operation_id})"
    try:
        done = _git(root, "-c", f"user.name={COMMITTER_NAME}",
                     "-c", f"user.email={COMMITTER_EMAIL}",
                     "commit", "--only", "-m", message, "--", MANIFEST)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"git could not be run ({_why(exc)})"
    if done.returncode != 0:
        return None, f"the commit failed ({_git_reason(done)})"
    return "ok", ""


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
    states: "off" when this install names no edge working copy; "nothing"
    when the list had no row to put right; "updated" when it names the new
    folder and the working copy carries the commit; "not-updated" with the
    reason when nothing could be done; and "updated-uncommitted" when the
    list names the new folder but the working copy could not carry the
    commit. A state of "off" and a clean "nothing" or "updated" carry no
    sentence; every other state carries one, never silent (feature 1093).
    The whole of one step runs under one lock, so two renames completing at
    the same moment cannot write the list over each other.
    """
    with _UPDATE_LOCK:
        return _update(old, new, operation_id)


def _update(old: str, new: str, operation_id: str = "") -> tuple[str, str]:
    copy = os.getenv(WORKING_COPY_ENV, "").strip()
    if not copy:
        return "off", ""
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
            # 0: on a branch. 1: not on one, a state the step can carry and
            # say. Anything else is a git that could not read the state.
            return "not-updated", _STATE_UNREADABLE.format(_git_reason(branch))
        dirty_lines = [line for line in dirty.stdout.splitlines() if line.strip()]
        if dirty_lines and all(line.startswith("??") for line in dirty_lines):
            return ("not-updated",
                    "The edge check's list was not updated: the list is not tracked in the "
                    "edge working copy's git checkout and was left as it is")
        own_changes = bool(dirty_lines)
        staged_others = [line for line in staged.stdout.splitlines()
                         if line and line[0] not in (" ", "?")]
        on_branch = branch.returncode == 0

        if not changed:
            if not own_changes:
                return "nothing", alone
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
                if not on_branch:
                    # The same rule the step's own path keeps: a working copy
                    # not on a branch carries the change on disk — the check
                    # reads the file, not the commit — but no branch carries
                    # it, and that is said.
                    return ("updated-uncommitted", _join(
                        "The list carried this rename's own change uncommitted, from a step "
                        "that did not finish, but the working copy is not on a branch, so it "
                        "was not committed here", alone))
                state, why = _commit_list(root, old, new, operation_id)
                if state is None:
                    return ("not-updated",
                            f"The edge check's list was not updated: the list carried this "
                            f"rename's own change uncommitted from a step that did not finish, "
                            f"and {why}, so it stands uncommitted and was left as it is")
                return "updated", _join(
                    "The list carried this rename's own change uncommitted, from a step that "
                    "did not finish, and this run committed it", alone)
            return "not-updated", _OWN_CHANGES
        # The list has rows to put right. The working copy must be clean of
        # its own changes and of staged work before anything is written.
        if own_changes:
            return "not-updated", _OWN_CHANGES
        if staged_others:
            return ("not-updated",
                    "The edge check's list was not updated: the edge working copy carries "
                    "changes staged for commit and was left as they are")
        # The list must still be the text this step read: a change made while
        # the step was running is not this step's to overwrite.
        try:
            current = manifest.read_text()
        except OSError:
            current = None
        if current != text:
            return ("not-updated",
                    "The edge check's list was not updated: the list changed while this step "
                    "was running and was left as it is")
        written = _write_list(manifest, rewritten)
        if written:
            return "not-updated", f"The edge check's list was not updated: {written}"
        if not on_branch:
            return ("updated-uncommitted", _join(
                "The edge check's list now names the new folder, but the working copy is not "
                "on a branch, so the change was not committed", alone))
        state, why = _commit_list(root, old, new, operation_id)
        if state is None:
            # A commit that failed leaves the list not as it was unless it is
            # put back: the step failed, and the record says so and the list
            # stands exactly as it stood.
            restored = _write_list(manifest, text)
            if restored:
                return ("not-updated",
                        f"The edge check's list was not updated: {why}, and the list could not "
                        f"be put back ({restored})")
            return ("not-updated",
                    f"The edge check's list was not updated: {why}, so the list was left "
                    f"exactly as it is")
        return "updated", alone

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