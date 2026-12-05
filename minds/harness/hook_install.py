"""How a tracked hook file is put in place: kept first, replaced whole.

Both hook installers (the per-message and after-turn programs, and the dsh
memory programs) use this, so a copy is replaced the same way everywhere.

* What a file replaces is kept beside it as ``<name>.before-install-<UTC date
  and time>``, for example ``auto_remember.sh.before-install-20261205T184100Z``.
  If two installs land in the same second the second gets ``.1``, and so on:
  an earlier copy is never overwritten.
* The new file is written to a temporary name in the same folder and moved
  over the old one in one step. A program that is running while it is
  replaced (an after-turn save takes tens of seconds, and the shell reads a
  script as it goes) keeps reading the old file, or starts the new one, and
  never reads half of either.
"""
from __future__ import annotations

import datetime as _dt
import os
import shutil
import tempfile
from pathlib import Path


class LinkRefused(OSError):
    """The file to replace is a link. A link in a mind's folder can point anywhere the
    installing account can write, so it is never read, copied or written through."""


def _refuse_link(path: Path) -> None:
    if Path(path).is_symlink():
        raise LinkRefused(f"{Path(path).name} is a link, so nothing was read or written; "
                          "remove the link and run it again")


def backup_path(path: Path, now: _dt.datetime | None = None) -> Path:
    """Where the copy of ``path`` about to be replaced goes."""
    stamp = (now or _dt.datetime.now(_dt.timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.before-install-{stamp}")
    n = 0
    while backup.exists():
        n += 1
        backup = path.with_name(f"{path.name}.before-install-{stamp}.{n}")
    return backup


def keep(path: Path, now: _dt.datetime | None = None) -> Path:
    """Copy ``path`` beside itself under a dated name; the copy's path."""
    _refuse_link(path)
    backup = backup_path(path, now)
    shutil.copyfile(path, backup)
    return backup


def replace_whole(source: Path, out: Path, mode: int = 0o755) -> None:
    """Put ``source``'s bytes at ``out`` in one step."""
    _refuse_link(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{out.name}.", suffix=".install-tmp", dir=out.parent)
    os.close(handle)
    try:
        shutil.copyfile(source, name)
        os.chmod(name, mode)
        os.replace(name, out)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def write_text_whole(path: Path, text: str, *, keep_old: bool = True) -> None:
    """Put ``text`` at ``path`` in one step; what it replaces, when it differs, is
    kept first under a dated name unless ``keep_old`` is false (a put-back of a
    copy that was just kept)."""
    _refuse_link(path)
    if keep_old and path.is_file() and path.read_text() != text:
        keep(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".install-tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "w") as out:
            out.write(text)
        os.chmod(name, path.stat().st_mode & 0o7777 if path.exists() else 0o644)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)
