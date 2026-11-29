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
import shutil
from pathlib import Path

#: Where the tracked copy is kept in this repository.
SCRIPT = Path(__file__).resolve().parent / "prompt_hook_scripts" / "contextual_retrieval.py"

#: Where each kind of mind keeps its copy, under ``minds/<name>/``.
LOCATIONS = {"claude": ".claude/hooks", "codex": ".codex/hooks"}


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def target(mind_dir: Path, kind: str) -> Path:
    if kind not in LOCATIONS:
        raise ValueError(f"no such kind of mind: {kind!r}; one of {sorted(LOCATIONS)}")
    return Path(mind_dir) / LOCATIONS[kind] / "contextual_retrieval.py"


def install(mind_dir: Path, kind: str) -> Path:
    """Write the tracked copy into this mind's folder; the path written."""
    out = target(mind_dir, kind)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SCRIPT, out)
    out.chmod(0o755)
    return out


def drifted(minds_dir: Path) -> list[str]:
    """Every installed copy under ``minds_dir`` that is not the tracked one,
    as ``<mind>/<kind>``. A mind with no copy is not listed: it has nothing
    running that could be old."""
    want = _digest(SCRIPT)
    found: list[str] = []
    for mind in sorted(Path(minds_dir).iterdir()):
        for kind in LOCATIONS:
            copy = target(mind, kind)
            if copy.is_file() and _digest(copy) != want:
                found.append(f"{mind.name}/{kind}")
    return found
