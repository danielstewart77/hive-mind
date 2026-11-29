"""Story 948: a session whose soul or recent memories cannot be read still
starts, with the failure in plain words in its context; one whose reads work
gets nothing added. The memory store is a real local HTTP server, the one
place the process stops being ours."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

NS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "nervous-system"))
sys.path.insert(0, NS)


class _Store:
    def __init__(self, soul_status=200, memory_status=200, soul_body=None, long_detail=False):
        outer = self
        soul = soul_body or {"results": [{"entity": "Bob", "found": True, "matches": [
            {"properties": {"soul_values": ["I am Bob"]}}]}]}
        memories = [{"data_class": "fact", "content": "likes tea", "score": 0.9}]

        class H(BaseHTTPRequestHandler):
            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self._send(soul_status, soul if soul_status == 200
                           else {"detail": "x" * 5000 if long_detail else "Invalid token"})

            def do_GET(self):
                self._send(memory_status, memories if memory_status == 200
                           else {"detail": "Invalid token"})

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


def _compose(monkeypatch, store):
    from comms import bootstrap_loader as bl
    monkeypatch.setattr(bl, "LUCENT_URL", store.url)
    monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF_FILE", "/nonexistent")
    monkeypatch.delenv("HIVE_PROMPT_BLOCKS_OFF", raising=False)
    return asyncio.run(bl.compose_prompt_blocks(
        mind_id="b9f2", mind_name="bob", client_ref=None))


def test_refused_reads_still_compose_and_say_what_is_missing_and_why(monkeypatch):
    with _Store(soul_status=403, memory_status=403) as store:
        prompt = _compose(monkeypatch, store)

    assert "your soul" in prompt and "the newest memories loaded when this session opened" in prompt
    assert "behaviour rule" not in prompt and "behavior rule" not in prompt
    assert prompt.count("refused") == 2 and "403" in prompt and "Invalid token" in prompt
    assert "first reply" in prompt
    assert "I am Bob" not in prompt


def test_only_the_unreadable_one_is_named(monkeypatch):
    with _Store(memory_status=500) as store:
        prompt = _compose(monkeypatch, store)

    assert "<soul>\nI am Bob\n</soul>" in prompt
    assert "the newest memories loaded when this session opened" in prompt
    assert "your soul" not in prompt


def test_working_reads_add_no_error_text(monkeypatch):
    with _Store() as store:
        prompt = _compose(monkeypatch, store)

    assert prompt == ("<soul>\nI am Bob\n</soul>\n\n<recent-memory>\n"
                      "- (fact) likes tea [score=0.90]\n</recent-memory>")


def test_a_refusal_found_inside_an_otherwise_fine_answer_is_named(monkeypatch):
    body = {"results": [{"entity": "Bob", "found": False, "matches": [],
                         "error": "the graph could not be read"}]}
    with _Store(soul_body=body) as store:
        prompt = _compose(monkeypatch, store)

    assert "your soul" in prompt and "the graph could not be read" in prompt


def test_a_soul_that_is_not_there_is_named_not_left_silent(monkeypatch):
    body = {"results": [{"entity": "Bob", "found": False, "count": 0, "matches": []}]}
    with _Store(soul_body=body) as store:
        prompt = _compose(monkeypatch, store)

    assert "your soul" in prompt and "no soul" in prompt


def test_an_answer_of_an_unexpected_shape_is_named_and_the_session_still_composes(monkeypatch):
    with _Store(soul_body=["not", "an", "object"]) as store:
        prompt = _compose(monkeypatch, store)

    assert "your soul" in prompt and "unexpected" in prompt
    assert "the newest memories" not in prompt


def test_the_stores_own_words_are_cut_so_a_notice_stays_short(monkeypatch):
    with _Store(soul_status=403, long_detail=True) as store:
        prompt = _compose(monkeypatch, store)

    assert "x" * 201 not in prompt and "x" * 150 in prompt


def test_a_soul_not_recorded_is_told_in_its_own_words_not_as_a_failed_read(monkeypatch):
    body = {"results": [{"entity": "Bob", "found": False, "count": 0, "matches": []}]}
    with _Store(soul_body=body) as store:
        prompt = _compose(monkeypatch, store)

    assert "no soul is recorded for this mind" in prompt
    assert "could not read it" not in prompt
    assert "found this missing" in prompt


def test_an_unreadable_mind_record_is_named_and_the_soul_is_not_looked_up_under_a_made_up_name(
        monkeypatch):
    from comms import bootstrap_loader as bl
    with _Store() as store:
        monkeypatch.setattr(bl, "LUCENT_URL", store.url)
        monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF_FILE", "/nonexistent")
        monkeypatch.delenv("HIVE_PROMPT_BLOCKS_OFF", raising=False)
        prompt = asyncio.run(bl.compose_prompt_blocks(
            mind_id="b9f2", mind_name="", client_ref=None,
            mind_unresolved="this mind's own record could not be read (OSError)"))

    assert "not looked for" in prompt and "own record could not be read" in prompt
    assert "I am Bob" not in prompt
    assert "the newest memories" not in prompt


def test_a_soul_switched_off_on_purpose_gets_no_notice(monkeypatch):
    from comms import bootstrap_loader as bl
    with _Store() as store:
        monkeypatch.setattr(bl, "LUCENT_URL", store.url)
        monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF", "b9f2=soul")
        prompt = asyncio.run(bl.compose_prompt_blocks(
            mind_id="b9f2", mind_name="", client_ref=None,
            mind_unresolved="this mind has no record in the hive"))

    assert "memory-read-failure" not in prompt


def test_a_soul_switched_off_by_mind_name_still_gets_no_notice_when_the_record_is_unreadable(
        monkeypatch):
    from comms import bootstrap_loader as bl
    with _Store() as store:
        monkeypatch.setattr(bl, "LUCENT_URL", store.url)
        monkeypatch.setenv("HIVE_PROMPT_BLOCKS_OFF", "bob=soul")
        prompt = asyncio.run(bl.compose_prompt_blocks(
            mind_id="bob", mind_name="", client_ref=None,
            mind_unresolved="this mind's own record could not be read (OSError)"))

    assert "memory-read-failure" not in prompt
