"""Memory work goes to the front of the local model server's line (feature 1119).

The local model server is vLLM with priority scheduling: a request carrying a
lower `priority` is served before requests waiting with it, and every request
that names none has the default 0. Each program that does memory work -- the
after-turn save (shell and dsh), the remember skill, the memory store's prune
classifier -- marks its call, and waits fifteen minutes for the answer,
because the server is one card shared by every mind and a request can wait
behind the longest running one.

Every program is the real tracked file. The only stand-ins are where the
process stops being ours: a local HTTP server, or the HTTP transport.
"""
from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_after_turn_save_failures import (  # noqa: E402
    DSH_DIR, NO_SAVE, WORKING, _Server, _env, _run_shell, _transcript, _verdict_route,
)

ROOT = Path(__file__).resolve().parents[2]
REMEMBER = ROOT / "specs" / "skills" / "remember" / "remember.sh"


def test_the_after_turn_save_asks_for_its_verdict_as_memory_work(tmp_path):
    routes = {**WORKING, "/ollama/structured": _verdict_route(NO_SAVE)}
    with _Server(routes) as server:
        _run_shell(tmp_path, server, wait_for_note=False)
        end = time.time() + 15
        while time.time() < end and "/ollama/structured" not in server.seen:
            time.sleep(0.1)

    (asked,) = [json.loads(b) for b in server.bodies["/ollama/structured"]]
    assert asked["memory_work"] is True


def test_remember_asks_for_its_classification_as_memory_work(tmp_path):
    specs = tmp_path / "project" / "specs" / "data-classes"
    specs.mkdir(parents=True)
    (specs / "current-state.md").write_text("---\nname: current-state\n---\nfacts\n")
    routes = {"/ollama/structured": (200, {"data_class": "current-state", "reason": "r",
                                           "action": "discard"})}
    with _Server(routes) as server:
        env = _env(tmp_path, server, HIVE_PROJECT_DIR=str(tmp_path / "project"))
        subprocess.run(["bash", str(REMEMBER)], input="the hive runs on one host",
                       text=True, env=env, timeout=30, capture_output=True)

    (asked,) = [json.loads(b) for b in server.bodies["/ollama/structured"]]
    assert asked["memory_work"] is True


class _Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_the_dsh_save_classifier_is_sent_ahead_and_waits_fifteen_minutes(monkeypatch):
    sys.path.insert(0, str(DSH_DIR))
    spec = importlib.util.spec_from_file_location("_ar_1119", DSH_DIR / "auto_remember.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sent = []

    def urlopen(req, timeout=None):
        sent.append((json.loads(req.data), timeout))
        return _Reply(json.dumps({"choices": [{"message": {
            "content": json.dumps(NO_SAVE)}}]}).encode())

    monkeypatch.setattr(mod.hive.urllib.request, "urlopen", urlopen)

    mod.classify("http://proxy.test", "a-key", "judge", "classify this turn")

    ((body, waited),) = sent
    assert body["priority"] < 0
    assert waited == 15 * 60


def test_the_prune_classifier_is_sent_ahead_and_waits_fifteen_minutes(monkeypatch):
    sys.path.insert(0, str(ROOT / "nervous-system"))
    import lucent_api.prune_memory as prune

    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test")
    monkeypatch.setenv("INFERENCE_PROXY_KEY", "a-key")
    monkeypatch.setenv("LUCENT_CLASSIFIER_MODEL", "judge")
    sent = []

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": '{"keep": true}'}}]}

    def post(url, json=None, headers=None, timeout=None):
        sent.append((json, timeout))
        return _Resp()

    monkeypatch.setattr(prune.requests, "post", post)

    import asyncio
    verdict = asyncio.run(prune._classify("is this still true?", {"type": "object"}))

    assert verdict == {"keep": True}
    ((body, waited),) = sent
    assert body["priority"] < 0
    assert waited == 15 * 60
