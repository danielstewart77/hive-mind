"""Which version of the chat surfaces this container really runs (story 935).

    python -m surfaces.version [--expect 0.3.0]

Run inside a bot's container (`docker exec`). It prints the installed
`hive-surfaces` version as JSON and exits 0, or exits 1 when the package is not
installed or is not the version the operator expects, so a container still on
old code is named rather than assumed. Nothing is changed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from importlib import metadata

PACKAGE = "hive-surfaces"
#: The one place the expected version is read from when `--expect` is not given:
#: the container's own environment, set by the release.
EXPECT_ENV = "HIVE_SURFACES_EXPECTED_VERSION"


class WrongVersion(RuntimeError):
    """The container runs a different surfaces package than the release names."""


def require_expected_at_start() -> str | None:
    """Called by a bot before it starts. When the release names a version
    (HIVE_SURFACES_EXPECTED_VERSION) and the installed one differs, or the
    package is missing, the bot refuses to start with a plain error, so a
    container on old code stops loudly instead of serving. Returns the installed
    version. With no expected version set, returns it too and the caller logs
    that nothing was checked."""
    report, code = check(os.environ.get(EXPECT_ENV) or None)
    if code:
        raise WrongVersion(report["problem"])
    return report["installed"]


def installed_version() -> str | None:
    """The installed package's version, or None when it is not installed."""
    try:
        return metadata.version(PACKAGE)
    except metadata.PackageNotFoundError:
        return None


def check(expect: str | None) -> tuple[dict, int]:
    version = installed_version()
    report: dict = {"package": PACKAGE, "installed": version, "expected": expect}
    if version is None:
        report["problem"] = (f"{PACKAGE} is not installed in this container, so it is "
                             "not running the in-repo surfaces")
        return report, 1
    if expect and version != expect:
        report["problem"] = (f"this container runs {PACKAGE} {version}, not the {expect} "
                             "the release names: it was not rebuilt")
        return report, 1
    return report, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--expect", help="the version this release names")
    args = parser.parse_args(argv)
    expect = args.expect or os.environ.get(EXPECT_ENV)
    if not expect:
        print(json.dumps({"package": PACKAGE, "installed": installed_version(),
                          "problem": f"no expected version: give --expect or set {EXPECT_ENV}; "
                                     "a check against nothing would pass whatever is installed"}))
        return 2
    report, code = check(expect)
    print(json.dumps(report))
    return code


if __name__ == "__main__":
    sys.exit(main())
