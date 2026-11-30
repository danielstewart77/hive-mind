"""A message longer than the memory store accepts as a search is searched on a
shortened form, and the mind is told so (story 958). Each tracked copy is run as
the real file against a local server that refuses what the real store refuses."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "claude-codex": (ROOT / "minds/harness/prompt_hook_scripts/contextual_retrieval.py", ["--memory"]),
    "dsh": (ROOT / "minds/harness/dsh_hook_scripts/contextual_retrieval.py", []),
}
LIMIT = 65536


def _store(seen):
    class H(BaseHTTPRequestHandler):
        def _go(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            path = self.path.split("?")[0]
            status, body = 200, {"entries": [], "results": []}
            if path == "/memory/retrieve":
                q = json.loads(raw)["query"]
                seen.append(q)
                if len(q.encode()) > LIMIT:
                    status, body = 413, {"detail": "query is too long"}
                else:
                    body = {"memories": [{"content": "likes tea", "mind_id": "m1", "score": 0.9,
                                          "debug": {"bucket": "cosine"}}]}
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    server = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run(name, tmp_path, prompt):
    seen = []
    server = _store(seen)
    path, args = COPIES[name]
    url = f"http://127.0.0.1:{server.server_port}"
    env = {"PATH": "/usr/bin:/bin", "MIND_ROOT": str(tmp_path), "MIND_ID": "m1",
           "LUCENT_URL": url, "LUCENT_URL_SELF": url, "LUCENT_BEARER_TOKEN": "k",
           "STANDING_STATE_DIR": str(tmp_path / "state"), "HIVE_SESSION_ID": "c1",
           "AUTO_REMEMBER_LOG_DIR": str(tmp_path / "log")}
    try:
        proc = subprocess.run([sys.executable, str(path), *args],
                              input=json.dumps({"prompt": prompt, "session_id": "s1"}),
                              capture_output=True, text=True, env=env, timeout=30)
    finally:
        server.shutdown()
        server.server_close()
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"], seen


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_message_over_the_limit_is_searched_on_its_last_part_and_the_mind_is_told(name, tmp_path):
    prompt = "START question about tea. " + ("é" * 44000) + " END of the message"
    assert len(prompt.encode()) > LIMIT

    context, seen = _run(name, tmp_path, prompt)

    assert len(seen) == 1 and len(seen[0].encode()) <= LIMIT
    assert seen[0].endswith("END of the message") and not seen[0].startswith("START")
    assert "likes tea" in context
    assert "memory-search-cut" in context and "everything before that was not searched" in context
    assert "memory-read-failure" not in context


@pytest.mark.parametrize("name", sorted(COPIES))
def test_a_message_within_the_limit_is_searched_whole_with_no_cut_notice(name, tmp_path):
    context, seen = _run(name, tmp_path, "what do I like to drink")

    assert seen == ["what do I like to drink"]
    assert "memory-search-cut" not in context
