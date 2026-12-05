"""Carry the administrator's existing Google and LinkedIn sign-in files into
the database as that person's own connections. Run once, by the operator, at
the merge; never by a mind, and never by a test against real files.

    docker exec hive-tools python carry_over.py --check
    docker exec hive-tools python carry_over.py [--person NAME]

It reads the three files the tools used to read (`token.json`,
`calendar_token.json`, `linkedin_token.json` in the credentials folder, which
the container mounts read-only), checks that each is a sign-in it can use, and
writes one connection for each into the database for one person. It prints
what it did by account name and count and never a sign-in's text. It changes
no file. `--check` says what it would do and writes nothing.

Who the person is: `--person NAME`, or, with none named, the hive's one
enabled administrator. With several or none it refuses and names them, as the
board's step does: it never picks by who was made first.

Safe to run twice: an account the person has already connected is left as it
is and said so; nothing is overwritten.

Exit 0: done (or every account already connected, said). Exit 2: refused,
(also when none of the three files is found), with the reason; nothing
was written. Exit 1: failed part-way; nothing was written (one transaction).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

#: file name, the accounts it carries, and the words for it.
FILES = (
    ("token.json", ("gmail",), "Google mail"),
    ("calendar_token.json", ("calendar",), "Google calendar"),
    ("linkedin_token.json", ("linkedin",), "LinkedIn"),
)

DEFAULT_DIR = "/app/credentials"


class Refused(Exception):
    """The carry-over cannot proceed; nothing was written."""


def _readable_signin(path: Path, service: str) -> tuple[str, str | None]:
    """The file's text and the account name it names, or a refusal that names
    the file and never its contents."""
    try:
        text = path.read_text()
        info = json.loads(text)
    except OSError as exc:
        raise Refused(f"{path.name} could not be read ({type(exc).__name__}); "
                      "nothing was written.") from exc
    except ValueError as exc:
        raise Refused(f"{path.name} is not a sign-in the tools can read (it "
                      "is not valid JSON); nothing was written.") from exc
    if not isinstance(info, dict):
        raise Refused(f"{path.name} is not a sign-in the tools can read; "
                      "nothing was written.")
    if service == "linkedin":
        needed = ("access_token", "user_id")
        account = info.get("name")
    else:
        needed = ("refresh_token", "client_id", "client_secret")
        account = info.get("account")
    missing = [key for key in needed if not info.get(key)]
    if missing:
        raise Refused(f"{path.name} lacks {', '.join(missing)}, so it is not "
                      "a sign-in that can be renewed; nothing was written.")
    return text, (str(account) if account else None)


async def _person(named: str | None) -> dict:
    import store

    admins = sorted(await store.admin_usernames())
    if named:
        wanted = named.strip().lower()
        row = await store.person(wanted)
        if row is None or row["disabled_at"] is not None:
            raise Refused(f"{wanted!r} is not an enabled account; nothing "
                          "was written.")
        return row
    if len(admins) != 1:
        found = ", ".join(admins) if admins else "none"
        raise Refused(
            f"this hive has {len(admins)} enabled administrators ({found}), "
            "so whose files these are is not guessed. Run it again with "
            "--person NAME.")
    row = await store.person(admins[0])
    assert row is not None
    return row


async def carry(directory: Path, person: str | None, check: bool,
                say=print) -> int:
    import hive_data
    import store
    from hive_data import tools

    await store.open()
    try:
        who = await _person(person)
        found = []
        for name, services, label in FILES:
            path = directory / name
            if not path.exists():
                say(f"{label}: no {name} in the credentials folder; skipped.")
                continue
            for service in services:
                text, account = _readable_signin(path, service)
                found.append((service, label, text, account))
        if not found:
            raise Refused(
                f"none of {', '.join(n for n, _, _ in FILES)} is in "
                f"{directory}, so there is nothing to carry over and "
                f"{who['username']} has connected nothing by this run. Check "
                "that the credentials folder is mounted where this expects "
                "it (--credentials-dir), or have the person connect on the "
                "Connections page; nothing was written.")
        mine = {row["service"] for row in await tools.connections_of(who["id"])}
        todo = []
        for service, label, text, account in found:
            if service in mine:
                say(f"{label}: {who['username']} has already connected it; "
                    "left as it is.")
            else:
                todo.append((service, label, text, account))
        if check:
            for _, label, _, _ in todo:
                say(f"{label}: would be connected for {who['username']}.")
            say(f"Checked for {who['username']}: {len(todo)} to connect, "
                "nothing written.")
            return 0
        now = int(time.time())
        async with hive_data.transaction() as unit:
            for service, _, text, account in todo:
                await tools.save_connection(who["id"], service, text, account,
                                            now, unit=unit)
        for _, label, _, _ in todo:
            say(f"{label}: connected for {who['username']}.")
        say(f"Done for {who['username']}: {len(todo)} connected.")
        return 0
    finally:
        await store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="carry_over.py")
    parser.add_argument("--person", default=None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--credentials-dir",
                        default=os.environ.get("CARRY_OVER_DIR", DEFAULT_DIR))
    args = parser.parse_args(argv)
    try:
        return asyncio.run(carry(Path(args.credentials_dir), args.person,
                                 args.check))
    except Refused as refused:
        print(f"Refused: {refused}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - said, never silent
        print(f"Failed: {type(exc).__name__}: {exc}. Nothing was written.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
