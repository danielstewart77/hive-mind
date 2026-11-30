"""A memory search after a quiet spell is answered, or the mind is told plainly
what happened (stories 956 and 958). Each tracked copy of the per-message program
is run as the real file against a local server that stands in for the memory
store, which is slow on its first answer the way the shared embedding model is
after a quiet spell."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "claude-codex": (ROOT / "minds/harness/prompt_hook_scripts/contextual_retrieval.py", ["--memory"]),
    "dsh": (ROOT / "minds/harness/dsh_hook_scripts/contextual_retrieval.py", []),
}


def _store(delays, status=200):
    """A store whose n-th search waits delays[n] seconds (the last one repeats)."""
    calls = []

    class H(BaseHTTPRequestHandler):
        def _go(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = self.path.split("?")[0]
            code, body = 200, {"entries": [], "results": []}
            if path == "/memory/retrieve":
                n = len(calls)
                calls.append(time.monotonic())
                time.sleep(delays[min(n, len(delays) - 1)])
                if status != 200:
                    code, body = status, {"detail": "no"}
                else:
                    body = {"memories": [{"content": "likes tea", "mind_id": "m1", "score": 0.9,
                                          "debug": {"bucket": "cosine"}}]}
            data = json.dumps(body).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    server.daemon_threads = True
    server.calls = calls
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run(name, tmp_path, server_or_url, prompt="what do I like"):
    path, args = COPIES[name]
    url = server_or_url if isinstance(server_or_url, str) else f"http://127.0.0.1:{server_or_url.server_port}"
    env = {"PATH": "/usr/bin:/bin", "MIND_ROOT": str(tmp_path), "MIND_ID": "m1",
           "LUCENT_URL": url, "LUCENT_URL_SELF": url, "LUCENT_BEARER_TOKEN": "test-key-not-real",
           "STANDING_STATE_DIR": str(tmp_path / "state"), "HIVE_SESSION_ID": "c1",
           "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
    proc = subprocess.run([sys.executable, str(path), *args],
                          input=json.dumps({"prompt": prompt, "session_id": "s1"}),
                          capture_output=True, text=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]


def _stop(server):
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_search_that_times_out_on_a_cold_start_is_tried_once_more_and_answered(name, tmp_path):
    # First answer takes far longer than the first try waits; the second is instant.
    server = _store([30.0, 0.0])
    try:
        context = _run(name, tmp_path, server)
    finally:
        _stop(server)

    assert "likes tea" in context
    assert "memory-read-failure" not in context
    assert len(server.calls) == 2
    # The second try is made only after the first has failed, not alongside it.
    assert server.calls[1] - server.calls[0] >= 1.5


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_search_that_stays_slow_says_it_did_not_answer_in_time_on_two_tries_and_names_a_cold_start(
        name, tmp_path):
    server = _store([30.0])
    try:
        context = _run(name, tmp_path, server)
    finally:
        _stop(server)

    assert "memory-read-failure" in context
    assert "did not answer in time, on two tries" in context
    assert "cold start" in context
    assert len(server.calls) == 2


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_store_that_answers_with_an_error_is_not_asked_again_and_is_named_as_refusing(name, tmp_path):
    server = _store([0.0], status=403)
    try:
        context = _run(name, tmp_path, server)
    finally:
        _stop(server)

    assert "refused this mind's key" in context
    assert len(server.calls) == 1


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_store_that_is_not_there_is_named_as_unreachable_and_not_as_a_cold_start(name, tmp_path):
    context = _run(name, tmp_path, "http://127.0.0.1:9")

    assert "could not be reached, on two tries" in context
    assert "cold start" not in context
    assert "did not answer in time" not in context
