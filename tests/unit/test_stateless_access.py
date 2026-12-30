"""The access tool's commands, against a console the test serves itself.

The tool is imported and its commands are run for real; only the console is
a stand-in, a loopback server that records every request it is sent, with
the bearer that came with it. What is asserted is what the tool sent and
what it printed.
"""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_SCRIPT = (Path(__file__).resolve().parents[2]
           / "tools/stateless/access/access.py")
_spec = importlib.util.spec_from_file_location("access_tool", _SCRIPT)
access = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(access)

_TOKEN = "an-operator-token"
_GROUPS = [
    {"id": 3, "name": "Code minds", "created_at": 1.0,
     "members": [], "accesses": ["read-the-board"],
     "roles": [{"id": 7, "slug": "board-planner", "name": "Board Planner"}]},
    {"id": 11, "name": "3", "created_at": 2.0,
     "members": [], "accesses": [], "roles": []},
]
_ROLES = [
    {"id": 7, "slug": "board-planner", "name": "Board Planner"},
    {"id": 8, "slug": "operator", "name": "Operator"},
]


class _Console(BaseHTTPRequestHandler):
    def log_message(self, *args):
        del args

    def _answer(self, body, status=200):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.server.seen.append(
            (self.command, self.path, body,
             self.headers.get("Authorization")))
        if self.headers.get("Authorization") != f"Bearer {_TOKEN}":
            return self._answer({"detail": "Authentication required"}, 401)
        if self.command == "GET" and self.path == "/api/access/groups":
            return self._answer({"groups": _GROUPS,
                                 "accesses": ["read-the-board"]})
        if self.command == "GET" and self.path == "/api/roles":
            return self._answer({"roles": _ROLES})
        if self.command == "GET" and self.path == "/api/minds/nagatha/access":
            return self._answer({"mind_id": "id-nagatha", "mind": "nagatha",
                                 "owner": "daniel", "groups": [],
                                 "accesses": [{"access": "read-the-board",
                                               "has": True, "given": True,
                                               "taken_away": False,
                                               "decision": "given",
                                               "groups": []}]})
        if self.command == "DELETE" and self.path == "/api/access/groups/3":
            return self._answer({"ok": True})
        return self._answer({"ok": True})

    do_GET = do_POST = do_PUT = do_DELETE = _handle


@pytest.fixture
def console(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Console)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("HIVE_SITE_URL",
                       f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("MIND_KEY", _TOKEN)
    yield server
    server.shutdown()
    server.server_close()


def _writes(server):
    return [(m, p, b) for m, p, b, _ in server.seen if m != "GET"]


def _run(capsys, *argv):
    code = access.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_every_request_carries_the_operators_bearer_and_the_token_is_never_printed(
        console, capsys):
    code = access.main(["groups"])
    printed = capsys.readouterr()

    assert code == 0
    assert {auth for *_, auth in console.seen} == {f"Bearer {_TOKEN}"}
    assert _TOKEN not in printed.out + printed.err


def test_a_refused_credential_is_reported_as_such_without_printing_the_token(
        console, capsys, monkeypatch):
    monkeypatch.setenv("MIND_KEY", "a-wrong-one")

    code, answer = _run(capsys, "groups")

    assert code == 1
    assert answer["kind"] == "Refused"
    assert "refused" in answer["error"]
    assert "a-wrong-one" not in json.dumps(answer)


def test_an_unset_token_makes_no_request_and_says_what_is_missing(
        console, capsys, monkeypatch):
    monkeypatch.delenv("MIND_KEY")
    monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)

    code, answer = _run(capsys, "groups")

    assert code == 1
    assert "MIND_KEY" in answer["error"]
    assert console.seen == []


def test_show_reads_the_minds_accesses_by_id_or_name(console, capsys):
    code, answer = _run(capsys, "show", "nagatha")

    assert code == 0
    assert answer["mind"] == "nagatha"
    assert [("GET", "/api/minds/nagatha/access", None)] == [
        (m, p, b) for m, p, b, _ in console.seen]


def test_give_take_and_clear_name_the_mind_and_the_access(console, capsys):
    _run(capsys, "give", "nagatha", "read-the-board")
    _run(capsys, "take", "nagatha", "read-the-board")
    _run(capsys, "clear", "nagatha", "read-the-board")

    assert _writes(console) == [
        ("PUT", "/api/minds/nagatha/access/read-the-board",
         {"decision": "given"}),
        ("PUT", "/api/minds/nagatha/access/read-the-board",
         {"decision": "taken-away"}),
        ("DELETE", "/api/minds/nagatha/access/read-the-board", None),
    ]


def test_a_group_is_created_with_the_name(console, capsys):
    _run(capsys, "create-group", "Code minds")

    assert _writes(console) == [("POST", "/api/access/groups",
                                 {"name": "Code minds"})]


def test_a_group_is_addressed_by_id_or_name(console, capsys):
    _run(capsys, "delete-group", "Code minds")
    _run(capsys, "delete-group", "3")

    assert [p for _, p, _ in _writes(console)] == [
        "/api/access/groups/3", "/api/access/groups/3"]


def test_a_group_that_is_not_here_is_refused_in_words(console, capsys):
    code, answer = _run(capsys, "delete-group", "no-such-group")

    assert code == 1
    assert "no group 'no-such-group'" in answer["error"]
    assert answer["kind"] == "Refused"


def test_add_and_remove_member_name_the_group_and_the_mind(console, capsys):
    _run(capsys, "add-member", "Code minds", "nagatha")
    _run(capsys, "remove-member", "3", "nagatha")

    assert _writes(console) == [
        ("POST", "/api/access/groups/3/members", {"mind_id": "nagatha"}),
        ("DELETE", "/api/access/groups/3/members/nagatha", None),
    ]


def test_group_access_and_role_are_given_and_taken(console, capsys):
    _run(capsys, "give-group-access", "Code minds", "read-the-board")
    _run(capsys, "take-group-access", "Code minds", "read-the-board")
    _run(capsys, "give-group-role", "Code minds", "board-planner")
    _run(capsys, "take-group-role", "3", "7")

    assert _writes(console) == [
        ("POST", "/api/access/groups/3/access", {"access": "read-the-board"}),
        ("DELETE", "/api/access/groups/3/access/read-the-board", None),
        ("POST", "/api/access/groups/3/roles", {"role_id": 7}),
        ("DELETE", "/api/access/groups/3/roles/7", None),
    ]


def test_a_role_is_resolved_by_slug_or_id(console, capsys):
    _run(capsys, "give-group-role", "3", "operator")
    _run(capsys, "give-group-role", "3", "8")

    assert [b for _, _, b in _writes(console)] == [
        {"role_id": 8}, {"role_id": 8}]


def test_a_console_refusal_reaches_the_operator_as_its_detail(
        console, capsys):
    """A refusal the console answers with its plain sentence — a group that
    no longer exists, a name taken — is reported as that sentence, not as a
    bare code."""

    def _refuse(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.server.seen.append((self.command, self.path, None,
                                 self.headers.get("Authorization")))
        if self.headers.get("Authorization") != f"Bearer {_TOKEN}":
            return self._answer({"detail": "Authentication required"}, 401)
        return self._answer({"detail": "that group no longer exists"}, 404)

    original = (_Console._handle, _Console.do_GET, _Console.do_POST,
                _Console.do_PUT, _Console.do_DELETE)
    _Console._handle = _refuse
    _Console.do_GET = _Console.do_POST = _Console.do_PUT = _Console.do_DELETE = _refuse
    try:
        code, answer = _run(capsys, "groups")
    finally:
        (_Console._handle, _Console.do_GET, _Console.do_POST,
         _Console.do_PUT, _Console.do_DELETE) = original

    assert code == 1
    assert "that group no longer exists" in answer["error"]
    assert answer["kind"] == "Refused"