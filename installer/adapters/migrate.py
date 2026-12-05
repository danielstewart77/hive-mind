"""Deliverable A (shipped, hive-data PR #12): the schema check and apply.

As built, run in an image with hive_data installed (the comms image), with a
DSN reachable inside the hive network; `--dsn` defaults to HIVE_DATABASE_URL,
which is how the DSN is handed over here (never in an argv). One JSON object
on stdout:

    check  (read-only)  exit 0 ok, exit 2 problems:
        {"ok", "problems": [str], "recorded", "adopt", "pending": [{version, name}]}
    apply  exit 0 {"ok": true, "adopted", "applied", "version"}
           exit 2 refused, nothing written {"ok": false, "problems"}
           exit 1 a step failed {"ok": false, "failed": {version, name, error}, "applied"}

An unreachable database is exit 2 with the problem "cannot reach the
database: ...". One apply per database at a time (advisory lock).
"""

from __future__ import annotations

import os

from installer.shell import Shell, StepFailed

#: Whose board the board's existing rows become, when the hive has several
#: administrators. The operator names it in the installer's own environment;
#: the installer never chooses a person.
BOARD_OWNER_VAR = "HIVE_BOARD_OWNER"

_NAME_THE_OWNER = (
    " To say whose board it is, start the installer again with "
    f"{BOARD_OWNER_VAR}=NAME in its environment (NAME is an enabled account), "
    "or run `docker exec hive-comms python -m hive_data.migrate apply "
    "--board-owner NAME` yourself and then run the installer again.")


def _sentence(problems: list[str]) -> str:
    """The problems as sentences, each ending in a full stop."""
    # A problem that ends in a command to copy keeps no full stop: a dot
    # after it would be pasted into the command.
    return " ".join(p if p.rstrip().endswith((".", "!", "?")) or "Run:" in p
                    else p.rstrip() + "." for p in problems)


def _hint(problems: list[str]) -> str:
    return _NAME_THE_OWNER if any("--board-owner" in p for p in problems) else ""


def _noticed(report: dict) -> str:
    """What the run said besides its refusal, as a sentence to append."""
    said = report.get("notices") or []
    return (" Also: " + _sentence(said)) if said else ""


def shipped_version(steps_dir) -> int:
    """The highest step the checkout being installed ships, or 0."""
    import re
    from pathlib import Path
    folder = Path(steps_dir)
    if not folder.is_dir():
        raise StepFailed(f"the checkout ships no database steps folder at {folder}, so it cannot "
                         "be told whether the hive-comms image is current. Check that the "
                         "hive-mind checkout the installer uses is whole, then run it again.")
    found = [int(m[1]) for p in folder.iterdir() if (m := re.match(r"(\d+)_", p.name))]
    if not found:
        raise StepFailed(f"{folder} holds no database steps, so the checkout is not whole. "
                         "Check the hive-mind checkout the installer uses, then run it again.")
    return max(found)


def known_version(report: dict) -> int:
    """The highest step the image that answered knows, from its report."""
    seen = [*(report.get("recorded") or []), *(report.get("adopt") or []),
            *(p.get("version", 0) for p in report.get("pending") or [])]
    if "version" in report:
        seen.append(report["version"] or 0)
    return max(seen, default=0)


def require_current_image(report: dict, shipped: int) -> None:
    """Refuse an image that predates the checkout's own steps.

    The comms image is built from the checkout in the step before, so this
    fails only when that build was skipped or served a stale layer. Without
    this the run would finish at an older schema and tell nobody."""
    known = known_version(report)
    if shipped and known < shipped:
        raise StepFailed(
            f"the hive-comms image only knows database steps up to {known}, but this "
            f"checkout ships step {shipped}, so the newer steps would be left out and "
            "nothing else would say so. Rebuild it with `docker compose build --no-cache "
            "comms` from the install's compose file, then run the installer again.")

MODULE = "hive_data.migrate"
REFUSED_EXIT = 2
FAILED_EXIT = 1

_SCRIPT = r'''
import os, subprocess, sys
env = dict(os.environ, HIVE_DATABASE_URL=PAYLOAD["dsn"])
if PAYLOAD.get("board_owner"):
    env["HIVE_BOARD_OWNER"] = PAYLOAD["board_owner"]
try:
    p = subprocess.run([sys.executable, "-m", PAYLOAD["module"], PAYLOAD["verb"]], env=env,
                       capture_output=True, text=True, timeout=PAYLOAD["timeout"])
    print(json.dumps({"code": p.returncode, "stdout": p.stdout, "stderr": p.stderr[-4000:]}))
except subprocess.TimeoutExpired:
    print(json.dumps({"code": -1, "stdout": "", "stderr": "timed out"}))
'''


def _run(sh: Shell, verb: str, dsn: str, timeout: float) -> tuple[int, dict, str]:
    out = sh.in_network(_SCRIPT, {"module": MODULE, "verb": verb, "dsn": dsn, "timeout": timeout,
                         "board_owner": os.environ.get(BOARD_OWNER_VAR, "").strip()},
                        timeout=timeout + 60, redact=(dsn,))
    report: dict = {}
    for line in reversed((out.get("stdout") or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                report = json_loads(line)
                break
            except ValueError:
                continue
    stderr = (out.get("stderr") or "").replace(dsn, "***")
    return int(out.get("code", -1)), report, stderr


def json_loads(text: str) -> dict:
    import json
    value = json.loads(text)
    return value if isinstance(value, dict) else {}


def check(sh: Shell, dsn: str, timeout: float = 120) -> dict:
    """The check's report. Raises with every problem when the database cannot
    take the schema; nothing has been written either way."""
    code, report, stderr = _run(sh, "check", dsn, timeout)
    if code == 0:
        return report
    if code == REFUSED_EXIT:
        problems = report.get("problems") or ["refused"]
        raise StepFailed("the database cannot take the hive's schema: " + _sentence(problems)
                         + _noticed(report) + _hint(problems))
    raise StepFailed("the schema check could not run: " + " | ".join(stderr.strip().splitlines()[-4:]))


def apply(sh: Shell, dsn: str, timeout: float = 900) -> dict:
    code, report, stderr = _run(sh, "apply", dsn, timeout)
    if code == 0:
        return report
    if code == REFUSED_EXIT:
        problems = report.get("problems") or ["refused"]
        raise StepFailed("the schema was refused, nothing written: "
                         + _sentence(problems) + _noticed(report) + _hint(problems))
    if code == FAILED_EXIT and report.get("failed"):
        f = report["failed"]
        raise StepFailed(f"schema step {f.get('version')} {f.get('name')} failed: {f.get('error')}")
    raise StepFailed("applying the schema failed: " + " | ".join(stderr.strip().splitlines()[-6:]))
