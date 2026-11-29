"""A message whose fetches fail reaches the mind with the failure named in plain
words; one whose fetches work gets no error text (story 949).

The program under test is the tracked copy for each kind of mind, run as the
real file against a real local HTTP server standing in for the memory store,
the one place the process stops being ours. What is asserted is the context
the program produced, which is what the mind receives.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COPIES = {
    "dsh": ROOT / "minds" / "harness" / "dsh_hook_scripts" / "contextual_retrieval.py",
    "claude-codex": ROOT / "minds" / "harness" / "prompt_hook_scripts" / "contextual_retrieval.py",
}
KEY = "a-key-that-must-never-appear"


class _Store:
    """The memory store: each route answers with a status and a body."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []
        outer = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                outer.seen.append(self.path.split("?")[0])
                status, body = outer.routes.get(self.path.split("?")[0], (200, {}))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = _go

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


WORKING = {
    "/memory/list": (200, {"entries": [{"content": "Never guess.", "mind_id": "m1"}]}),
    "/memory/retrieve": (200, {"memories": [{"content": "likes tea", "mind_id": "m1",
                                             "score": 0.9, "debug": {"bucket": "cosine"}}]}),
    "/graph/query": (200, {"results": []}),
}


@pytest.fixture(params=sorted(COPIES))
def hook(request, tmp_path, monkeypatch):
    path = COPIES[request.param]
    for var in ("LUCENT_URL", "LUCENT_URL_SELF", "LUCENT_BEARER_TOKEN", "MIND_KEY", "MIND_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("MIND_ROOT", str(tmp_path))
    monkeypatch.setenv("MIND_ID", "m1")
    monkeypatch.setenv("LUCENT_BEARER_TOKEN", KEY)
    monkeypatch.syspath_prepend(str(path.parent))
    sys.modules.pop("hive_mind_env", None)
    spec = importlib.util.spec_from_file_location(f"_hook_{request.param}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("hive_mind_env", None)


def _run(hook, monkeypatch, store, prompt="what is Maurice doing?"):
    monkeypatch.setenv("LUCENT_URL", store.url)
    monkeypatch.setenv("LUCENT_URL_SELF", store.url)
    return hook.format_injection(prompt)


def test_a_refused_rules_fetch_names_the_missing_rules_and_why_in_that_message(hook, monkeypatch):
    routes = {**WORKING, "/memory/list": (403, {"detail": "Invalid token"})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert "your behaviour rules" in context
    assert "refused this mind's key" in context and "Invalid token" in context
    assert "Say so to the user" in context
    assert KEY not in context
    # The fetches that worked still arrive.
    assert "likes tea" in context


def test_each_failed_fetch_is_named_on_its_own_in_one_notice(hook, monkeypatch):
    routes = {**WORKING, "/memory/retrieve": (500, {"detail": "boom"}),
              "/graph/query": (200, {"unexpected": True})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert context.count("<memory-read-failure>") == 1
    assert "the memory search against the user's message" in context
    assert "the lookup of the people the message names" in context
    assert "your behaviour rules" not in context
    assert "Never guess." in context


def test_fetches_that_work_add_no_error_text(hook, monkeypatch):
    with _Store(WORKING) as store:
        context = _run(hook, monkeypatch, store)

    assert "memory-read-failure" not in context
    assert context.startswith("<standing-rules>\n- Never guess.\n</standing-rules>")


def test_a_store_that_honestly_has_nothing_is_not_reported_as_a_failure(hook, monkeypatch):
    routes = {"/memory/list": (200, {"entries": []}),
              "/memory/retrieve": (200, {"memories": []}),
              "/graph/query": (200, {"results": []})}
    with _Store(routes) as store:
        context = _run(hook, monkeypatch, store)

    assert context == ""


def test_a_store_that_cannot_be_reached_is_named_and_the_message_still_composes(hook, monkeypatch):
    monkeypatch.setenv("LUCENT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LUCENT_URL_SELF", "http://127.0.0.1:9")

    context = hook.format_injection("hello there")

    assert "could not be reached" in context and "your behaviour rules" in context
    assert KEY not in context


def test_a_mind_with_no_key_is_told_so_not_left_to_work_without_its_rules(hook, monkeypatch):
    monkeypatch.delenv("LUCENT_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("MIND_KEY", raising=False)
    monkeypatch.setenv("LUCENT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("LUCENT_URL_SELF", "http://127.0.0.1:9")

    context = hook.format_injection("hello there")

    assert "no key to present" in context


def test_a_mind_with_no_identity_is_told_its_own_rules_were_not_looked_for(hook, monkeypatch):
    monkeypatch.delenv("MIND_ID", raising=False)
    with _Store(WORKING) as store:
        context = _run(hook, monkeypatch, store)

    assert "no identity set" in context and "your behaviour rules" in context


def test_the_program_reports_before_its_own_time_runs_out(hook, monkeypatch):
    """The clock is injected: with no time left, nothing is asked and each
    fetch is named as not made, rather than the program being stopped silent."""
    now = {"t": 100.0}
    budget = hook.Budget(10, clock=lambda: now["t"])
    now["t"] += 11
    with _Store(WORKING) as store:
        monkeypatch.setenv("LUCENT_URL", store.url)
        monkeypatch.setenv("LUCENT_URL_SELF", store.url)
        context = hook.format_injection("what is Maurice doing?", budget=budget)
        asked = list(store.seen)

    assert asked == []
    assert "ran out of its own time" in context
    assert hook.DEADLINE_SECONDS < hook.HARNESS_LIMIT_SECONDS


def test_the_installed_copies_that_differ_from_the_tracked_one_are_named(tmp_path):
    from minds.harness import prompt_hooks

    fresh, old = tmp_path / "ada", tmp_path / "bob"
    prompt_hooks.install(fresh, "claude")
    prompt_hooks.install(old, "codex")
    (old / ".codex" / "hooks" / "contextual_retrieval.py").write_text("# an older copy\n")

    assert prompt_hooks.drifted(tmp_path) == ["bob/codex"]
