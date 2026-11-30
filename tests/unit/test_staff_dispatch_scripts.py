"""Stash's helper scripts present Stash's own key, never the administrator
credential (story 938). The real scripts run against a local server standing in
for the gateway, the one place the process stops being ours."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

DIR = Path(__file__).resolve().parents[2] / "tools" / "stateless" / "staff_dispatch"
ADMIN = "the-administrator-value"
OWN = "stashs-own-key-value"


def _gateway(seen):
    class H(BaseHTTPRequestHandler):
        def _go(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            body = json.dumps({"id": "sess-1"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _env(tmp_path, server, **extra):
    keyfile = tmp_path / "key"
    keyfile.write_text(OWN + "\n")
    env = {"PATH": os.environ["PATH"], "HIVE_PROJECT_DIR": str(tmp_path),
           "COMMS_URL": f"http://127.0.0.1:{server.server_port}", "MIND_KEY_FILE": str(keyfile),
           "COMMS_ADMIN_BEARER_TOKEN": ADMIN, "TURNS_DIR": str(tmp_path / "turns"),
           "SEND_SETTLE_SECONDS": "1"}
    env.update(extra)
    return env


def _brief(tmp_path):
    path = tmp_path / "brief.md"
    path.write_text("do the thing")
    return str(path)


def _wait_for(seen, count, seconds=8):
    end = time.time() + seconds
    while time.time() < end and len(seen) < count:
        time.sleep(0.1)


def test_send_presents_the_minds_own_key_from_its_key_file_not_the_administrator_value(tmp_path):
    seen = []
    server = _gateway(seen)
    try:
        subprocess.run(["bash", str(DIR / "send.sh"), "sess-1", _brief(tmp_path)],
                       env=_env(tmp_path, server), check=True, capture_output=True, timeout=30)
        _wait_for(seen, 1)
    finally:
        server.shutdown()

    assert seen and seen[0][2] == f"Bearer {OWN}"
    assert all(ADMIN not in (call[2] or "") for call in seen)


def test_dispatch_opens_the_conversation_and_sends_the_brief_with_the_minds_own_key(tmp_path):
    seen = []
    server = _gateway(seen)
    ledger = tmp_path / "ledger.py"
    ledger.write_text("import json; print(json.dumps({'id': 'task-1'}))\n")
    try:
        done = subprocess.run(
            ["bash", str(DIR / "dispatch.sh"), "mind-1", _brief(tmp_path), "a task", "what it is"],
            env=_env(tmp_path, server, STAFF_LEDGER=str(ledger), PYTHON="python3"),
            check=True, capture_output=True, text=True, timeout=30)
        _wait_for(seen, 2)
    finally:
        server.shutdown()

    assert "session=sess-1 task=task-1" in done.stdout
    assert [call[1] for call in seen][:2] == ["/sessions", "/sessions/sess-1/message"]
    assert all(call[2] == f"Bearer {OWN}" for call in seen)


@pytest.mark.parametrize("script,args", [("send.sh", ["s", "b"]), ("dispatch.sh", ["m", "b", "n", "d"])])
def test_a_mind_with_no_key_of_its_own_is_told_so_and_nothing_is_sent(tmp_path, script, args):
    seen = []
    server = _gateway(seen)
    try:
        env = _env(tmp_path, server, MIND_KEY_FILE=str(tmp_path / "missing"))
        done = subprocess.run(["bash", str(DIR / script), *args], env=env,
                              capture_output=True, text=True, timeout=30)
    finally:
        server.shutdown()

    assert done.returncode == 2 and "no key of its own" in done.stderr
    assert seen == []
