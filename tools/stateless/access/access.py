#!/usr/bin/env python3
"""The hive's access, one operation per call, over the console's own access
routes.

    access.py show MIND
    access.py give MIND ACCESS
    access.py take MIND ACCESS
    access.py clear MIND ACCESS
    access.py groups
    access.py create-group NAME
    access.py rename-group GROUP NAME
    access.py delete-group GROUP
    access.py add-member GROUP MIND
    access.py remove-member GROUP MIND
    access.py give-group-access GROUP ACCESS
    access.py take-group-access GROUP ACCESS
    access.py give-group-role GROUP ROLE
    access.py take-group-role GROUP ROLE

MIND is a mind's id or its name; the route finds it in the hive database,
so it works for a mind in the middle of a rename and for one created but
not yet started. GROUP is a group's numeric id or its name, resolved
through the console's own listing. ROLE is a role's slug or its numeric
id, resolved through the console's own listing. ACCESS is one name from
the hive's list — today, `read-the-board` — which the console refuses in
words when it is not.

`give` marks a single access as given to one mind, `take` marks it as
taken away from it — which beats every group and every role for that one
mind — and `clear` removes the decision, putting the mind back to whatever
its roles and groups give. Giving a decision a mind already has succeeds
and changes nothing.

Prints one JSON object on stdout. Exit 0 on success; exit 1 with
`{"error": ..., "kind": ...}` on stdout when the operation was refused or
failed; exit 2, the same shape, for a malformed command line.

**Through the console's own routes.** Access decides what a mind may reach
beyond its roles, and the console is the one place that keeps the record
and the groups. The console is `HIVE_SITE_URL` and the credential is this
mind's own key (`MIND_KEY`), which the console recognises as the
operator's from the roles it holds: a mind's key that is not the operator's
is refused every call here, and decides no access for itself or any other
mind. It is never printed, not even in an error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any
from urllib import error, request

_TIMEOUT = 30.0


class Refused(Exception):
    """An operation that ran and changed nothing the caller asked for."""


class _Parser(argparse.ArgumentParser):
    """A usage error is a JSON error too, not argparse's prose on stderr."""

    def error(self, message: str) -> None:  # type: ignore[override]
        print(json.dumps({"error": f"{self.prog}: {message}",
                          "kind": "UsageError"}))
        raise SystemExit(2)


# ── the console ────────────────────────────────────────────────────────


def _console() -> str:
    url = (os.getenv("HIVE_SITE_URL") or "").strip().rstrip("/")
    if not url:
        raise Refused("HIVE_SITE_URL is unset: it names the hive console "
                      "whose access this is.")
    return url


def _token() -> str:
    # An install from before a mind held one key gives the mind the same
    # credential under its gateway name, and the console accepts it there.
    token = (os.getenv("MIND_KEY") or os.getenv("COMMS_BEARER_TOKEN") or "").strip()
    if not token:
        raise Refused("MIND_KEY is unset, and so is the older "
                      "COMMS_BEARER_TOKEN: it is this mind's own key, and "
                      "without it the console answers every call with 401.")
    return token


def _call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    """One access route, with the operator's bearer.

    A 401 is a credential this install did not issue or did not match —
    including a mind's key that is not the operator's, which decides no
    access; a 403 is a route the token does not reach. Telling them apart
    is the whole difference between "rotate the token" and "that is not
    yours to do".
    """
    payload = json.dumps(body).encode() if body is not None else None
    req = request.Request(f"{_console()}{path}", data=payload, method=method)
    req.add_header("Authorization", f"Bearer {_token()}")
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with request.urlopen(req, timeout=_TIMEOUT) as answer:
            text = answer.read().decode() or "null"
    except error.HTTPError as exc:
        detail = _detail(exc)
        if exc.code == 401:
            raise Refused(
                f"the console refused the operator's access credential: {detail}"
            ) from exc
        if exc.code == 403:
            raise Refused(
                f"the access token does not reach {method} {path}: {detail}"
            ) from exc
        raise Refused(f"{method} {path}: {exc.code} {detail}") from exc
    except error.URLError as exc:
        raise Refused(
            f"the console at {_console()} did not answer: {exc.reason}"
        ) from exc
    return json.loads(text)


def _detail(exc: error.HTTPError) -> str:
    try:
        return str(json.loads(exc.read().decode()).get("detail") or exc.reason)
    except (ValueError, AttributeError, OSError):
        return str(exc.reason)


# ── finding a group and a role ─────────────────────────────────────────


def _groups() -> list[dict[str, Any]]:
    return list((_call("GET", "/api/access/groups") or {}).get("groups") or [])


def _find_group(ref: str) -> dict[str, Any]:
    """The group a numeric id or a name names.

    A numeric reference is tried as an id first and then as a name, since a
    group may be called "3".
    """
    ref = str(ref).strip()
    rows = _groups()
    if ref.isdigit():
        for row in rows:
            if row.get("id") == int(ref):
                return row
    for row in rows:
        if row.get("name") == ref:
            return row
    raise Refused(f"no group {ref!r} on this hive")


def _find_role(ref: str) -> dict[str, Any]:
    """The role a slug or a numeric id names, as the console lists it."""
    ref = str(ref).strip()
    rows = list((_call("GET", "/api/roles") or {}).get("roles") or [])
    if ref.isdigit():
        for row in rows:
            if row.get("id") == int(ref):
                return row
    for row in rows:
        if row.get("slug") == ref:
            return row
    raise Refused(f"no role {ref!r} on this hive")


# ── commands ───────────────────────────────────────────────────────────


def do_show(args) -> dict[str, Any]:
    return _call("GET", f"/api/minds/{args.mind}/access")


def do_give(args) -> dict[str, Any]:
    return _call("PUT", f"/api/minds/{args.mind}/access/{args.access}",
                 {"decision": "given"})


def do_take(args) -> dict[str, Any]:
    return _call("PUT", f"/api/minds/{args.mind}/access/{args.access}",
                 {"decision": "taken-away"})


def do_clear(args) -> dict[str, Any]:
    return _call("DELETE", f"/api/minds/{args.mind}/access/{args.access}")


def do_groups(args) -> dict[str, Any]:
    del args
    return _call("GET", "/api/access/groups")


def do_create_group(args) -> dict[str, Any]:
    return _call("POST", "/api/access/groups", {"name": args.name})


def do_rename_group(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    return _call("PUT", f"/api/access/groups/{gid}", {"name": args.name})


def do_delete_group(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    return _call("DELETE", f"/api/access/groups/{gid}")


def do_add_member(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    return _call("POST", f"/api/access/groups/{gid}/members",
                 {"mind_id": args.mind})


def do_remove_member(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    return _call("DELETE", f"/api/access/groups/{gid}/members/{args.mind}")


def do_give_group_access(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    return _call("POST", f"/api/access/groups/{gid}/access",
                 {"access": args.access})


def do_take_group_access(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    return _call("DELETE", f"/api/access/groups/{gid}/access/{args.access}")


def do_give_group_role(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    role_id = _find_role(args.role)["id"]
    return _call("POST", f"/api/access/groups/{gid}/roles",
                 {"role_id": role_id})


def do_take_group_role(args) -> dict[str, Any]:
    gid = _find_group(args.group)["id"]
    role_id = _find_role(args.role)["id"]
    return _call("DELETE", f"/api/access/groups/{gid}/roles/{role_id}")


# ── the command line ───────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="access.py", description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)

    def add(name, run, help_, *positional):
        sub = subs.add_parser(name, help=help_)
        for arg in positional:
            sub.add_argument(arg)
        sub.set_defaults(run=run)
        return sub

    add("show", do_show, "every access a mind has and how", "mind")
    add("give", do_give, "give one access to a mind, on its own", "mind", "access")
    add("take", do_take, "take an access away from one mind, beating every "
                         "role and group it has", "mind", "access")
    add("clear", do_clear, "clear the single decision, putting the mind back "
                           "to what its roles and groups give", "mind", "access")

    add("groups", do_groups, "every group of minds, its members and what it "
                             "was given")
    add("create-group", do_create_group, "make a group of minds", "name")
    add("rename-group", do_rename_group, "rename a group", "group", "name")
    add("delete-group", do_delete_group,
        "delete a group; its members and what it was given go with it", "group")
    add("add-member", do_add_member, "put a mind in a group", "group", "mind")
    add("remove-member", do_remove_member, "take a mind out of a group",
        "group", "mind")
    add("give-group-access", do_give_group_access, "give a group an access",
        "group", "access")
    add("take-group-access", do_take_group_access, "take an access away from "
                                                   "a group", "group", "access")
    add("give-group-role", do_give_group_role, "give a group of minds a role",
        "group", "role")
    add("take-group-role", do_take_group_role, "take a role away from a group",
        "group", "role")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        print(json.dumps(args.run(args), indent=2, sort_keys=True))
    except Refused as exc:
        print(json.dumps({"error": str(exc), "kind": "Refused"}))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())