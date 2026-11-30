"""The per-message memory search is given the time the memory store really needs
(story 956): a cold search that takes about three seconds is answered, not
reported as a failure. Each tracked copy is run as the real file against a local
server standing in for the memory store, which waits before it answers.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "claude-codex": (ROOT / "minds/harness/prompt_hook_scripts/contextual_retrieval.py", ["--memory"]),
    "dsh": (ROOT / "minds/harness/dsh_hook_scripts/contextual_retrieval.py", []),
}


def _slow_store(delay):
    """The first search takes `delay` seconds, as the first after a quiet spell does; the
    ones after it are answered at once, as the embedding service is awake by then."""
    seen = []
    class H(BaseHTTPRequestHandler):
        def _go(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = self.path.split("?")[0]
            if path == "/memory/retrieve":
                seen.append(1)
                time.sleep(delay if len(seen) == 1 else 0)
                body = {"memories": [{"content": "likes tea", "mind_id": "m1", "score": 0.9,
                                      "debug": {"bucket": "cosine"}}]}
            elif path == "/memory/list":
                body = {"entries": []}
            else:
                body = {"results": []}
            data = json.dumps(body).encode()
            try:
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run(name, tmp_path, server):
    path, args = COPIES[name]
    url = f"http://127.0.0.1:{server.server_port}"
    env = {"PATH": "/usr/bin:/bin", "MIND_ROOT": str(tmp_path), "MIND_ID": "m1",
           "LUCENT_URL": url, "LUCENT_URL_SELF": url, "LUCENT_BEARER_TOKEN": "k",
           "STANDING_STATE_DIR": str(tmp_path / "state"), "HIVE_SESSION_ID": "c1",
           "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
    proc = subprocess.run([sys.executable, str(path), *args],
                          input=json.dumps({"prompt": "what do I like", "session_id": "s1"}),
                          capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_cold_memory_search_that_takes_three_seconds_is_answered_not_reported_as_failed(
        name, tmp_path):
    server = _slow_store(3.4)
    try:
        context = _run(name, tmp_path, server)
    finally:
        server.shutdown()
        server.server_close()

    assert "likes tea" in context
    assert "memory-read-failure" not in context
