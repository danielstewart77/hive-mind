"""The embedding model lucent searches with is kept loaded, and a warm-up that
fails is reported, never swallowed (story 956). The only stub is `requests.post`,
the point where the process stops being ours."""
from __future__ import annotations

import asyncio
import logging

import pytest
import requests

from lucent_api import lucent_memory

PROXY_ENV = {"INFERENCE_PROXY_URL": "http://proxy.invalid:8888", "INFERENCE_PROXY_KEY": "k",
             "LUCENT_EMBEDDING_MODEL": "m"}


@pytest.fixture(autouse=True)
def _proxy_settings(monkeypatch):
    for name, value in PROXY_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setitem(lucent_memory.warm_state, "ok", None)


class _Reply:
    def raise_for_status(self):
        pass

    def json(self):
        return {"data": [{"embedding": [0.1, 0.2]}]}


def test_a_warm_up_asks_the_proxy_for_one_embedding_and_records_that_it_worked(monkeypatch):
    sent = []
    monkeypatch.setattr(requests, "post", lambda url, **kw: sent.append((url, kw["json"])) or _Reply())

    ok = asyncio.run(lucent_memory.warm_embedding())

    assert ok is True and lucent_memory.warm_state["ok"] is True
    assert sent[0][0] == "http://proxy.invalid:8888/v1/embeddings"
    assert sent[0][1]["model"] == "m" and sent[0][1]["input"]


def test_a_warm_up_that_fails_is_logged_as_an_error_and_recorded_with_its_reason(monkeypatch, caplog):
    def down(url, **kw):
        raise requests.ConnectionError("proxy down")
    monkeypatch.setattr(requests, "post", down)

    with caplog.at_level(logging.ERROR, logger=lucent_memory.logger.name):
        ok = asyncio.run(lucent_memory.warm_embedding())

    assert ok is False and lucent_memory.warm_state["ok"] is False
    assert "proxy down" in lucent_memory.warm_state["error"]
    assert any("did not answer" in r.getMessage() and "proxy down" in r.getMessage()
               for r in caplog.records)


def test_the_keep_warm_loop_embeds_again_every_interval_and_survives_a_failed_one(monkeypatch):
    calls = []

    def post(url, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise requests.Timeout("slow")
        return _Reply()
    monkeypatch.setattr(requests, "post", post)

    async def run():
        task = asyncio.create_task(lucent_memory.keep_embedding_warm(0.05))
        await asyncio.sleep(0.4)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())

    assert len(calls) >= 3
    assert lucent_memory.warm_state["ok"] is True


def test_health_says_whether_the_embedding_model_answered(monkeypatch):
    from lucent_api import server
    monkeypatch.setitem(lucent_memory.warm_state, "ok", False)
    monkeypatch.setitem(lucent_memory.warm_state, "error", "ConnectionError: proxy down")

    assert server._embedding_status() == "not answering: ConnectionError: proxy down"
    monkeypatch.setitem(lucent_memory.warm_state, "ok", True)
    assert server._embedding_status() == "answering"
