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
itself names (`hive_dir`) and commits the result in the edge working copy
this install keeps, named by `HIVE_EDGE_WORKING_COPY` as this container
sees it. Unset, this install keeps no working copy and a rename leaves the
list alone. A working copy that is named and not there, a list that cannot
be read, a list carrying changes of its own, or a commit that fails is said
on the rename's record, never silent (feature 1093).

A row naming the old folder anywhere else is another machine's copy of a
Mind this site's rename does not move, and the folder it names is still
there: it is left alone and named on the record. The rows of the minds
Daniel set aside (Hex, Arnold, Zach and Dragoman) name their own machines
and are never under this hive's folder, so they are never touched.

The list's shape is the edge repository's and its own check pins it —
`targets` a list of rows, each a dict, `hive_dir` the hive folder — and a
manifest of another shape is refused, never rewritten.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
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


def _names_folder(path: str, folder: str) -> bool:
    """Whether a path spells a Mind's folder as a path segment: a `minds`
    component followed by `folder`."""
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
    rows left naming the old Mind outside the hive folder, and "" or the
    plain words of a manifest this does not rewrite. The text is the same
    JSON at the same shape — two-space indent, one trailing newline — so a
    commit in the working copy carries the rows and nothing else.

    A row changes where the list places its path under the manifest's own
    `hive_dir` — the folder this site's rename moves a Mind in — and names
    the old Mind's folder: the segment is renamed, and the row's label with
    it when the label names the old Mind, so the check's report calls the
    Mind by its new name. A row already placing the Mind under the new
    folder carries a label of the old Mind only when the list was put half
    right; its label is renamed too. Every other row is left alone: a row
    naming the old folder outside the hive folder is another machine's copy
    whose folder this rename does not move, and is returned for the record
    to name.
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
    if not isinstance(hive, str) or not hive.strip():
        return text, 0, [], ("the list names no hive folder (hive_dir), so a row naming a Mind's "
                             "folder cannot be told from another machine's copy")
    hive = hive.strip()
    hive_expanded = _expanded(hive)
    changed = 0
    left_alone: list[str] = []
    for row in targets:
        path = row.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        label = str(row.get("mind", "")).strip()
        if _under_hive(path, hive, hive_expanded):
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
    """
    copy = os.getenv(WORKING_COPY_ENV, "").strip()
    if not copy:
        return "off", ""
    root = Path(copy)
    if not root.is_dir():
        return ("not-updated",
                f"The edge check's list was not updated: the edge working copy named by "
                f"{WORKING_COPY_ENV} ({root}) is not there")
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
        alone = ("These rows name the old folder but the list does not place them under the "
                 "hive folder, so they were left alone: " + ", ".join(left_alone))
    if not changed:
        return "nothing", alone

    # The list has rows to put right. The working copy must be able to carry
    # the change before anything is written, so a list with changes of its
    # own is left exactly as it is.
    git = root / ".git"
    on_branch = True
    if git.exists():
        try:
            dirty = _git(root, "status", "--porcelain", "--", MANIFEST)
            staged = _git(root, "status", "--porcelain")
            branch = _git(root, "symbolic-ref", "--quiet", "HEAD")
        except (OSError, subprocess.TimeoutExpired) as exc:
            return ("not-updated",
                    f"The edge check's list was not updated: the working copy's git state could "
                    f"not be read ({_why(exc)})")
        if dirty.stdout.strip():
            return ("not-updated",
                    "The edge check's list was not updated: the list in the edge working copy "
                    "carries changes of its own and was left as they are")
        for line in staged.stdout.splitlines():
            if line and line[0] not in (" ", "?"):
                return ("not-updated",
                        "The edge check's list was not updated: the edge working copy carries "
                        "changes staged for commit and was left as they are")
        on_branch = branch.returncode == 0

    try:
        temporary = manifest.with_name(manifest.name + ".tmp")
        temporary.write_text(rewritten)
        os.replace(temporary, manifest)
    except OSError as exc:
        return ("not-updated",
                f"The edge check's list could not be written to {manifest} ({_why(exc)})")

    if not git.exists():
        return ("updated-uncommitted", _join(
            "The edge check's list now names the new folder, but the working copy is not a git "
            "checkout, so the change was not committed", alone))
    if not on_branch:
        return ("updated-uncommitted", _join(
            "The edge check's list now names the new folder, but the working copy is not on a "
            "branch, so the change was not committed", alone))
    message = f"the edge check's list follows the Mind rename {old} -> {new}"
    if operation_id:
        message += f" (operation {operation_id})"
    try:
        committed = _git(root, "-c", f"user.name={COMMITTER_NAME}",
                         "-c", f"user.email={COMMITTER_EMAIL}",
                         "commit", "--only", "-m", message, "--", MANIFEST)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ("updated-uncommitted", _join(
            "The edge check's list now names the new folder, but git could not be run "
            f"({_why(exc)}), so the change was not committed", alone))
    if committed.returncode != 0:
        return ("updated-uncommitted", _join(
            f"The edge check's list now names the new folder, but the commit failed "
            f"({_git_reason(committed)}), so the change stands uncommitted in the working copy",
            alone))
    return "updated", alone