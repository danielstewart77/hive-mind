"""The bot says an approval notice in the chat the gateway names, and tells the
gateway at once whether Telegram took it (feature 981, story 973).

The bot is the only program holding the bot's key, so it is the one that sends.
The gateway and Telegram are where the process stops being ours: the gateway is
a stand-in session, Telegram a stand-in bot. The bot's own code runs.
"""

import asyncio
import contextlib
from unittest.mock import MagicMock, patch

from telegram.error import Forbidden, NetworkError

import hive_surfaces.telegram_bot as tb
from hive_surfaces.config import SurfaceConfig, config, configure


class _Response:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _Gateway:
    """Hands over its waiting notices once, then nothing; records each report."""

    def __init__(self, notices):
        self._notices = notices
        self.reports = []
        self.asked = []

    def get(self, url, **_kw):
        self.asked.append(url)
        out, self._notices = self._notices, []
        return _Response(200, out)

    def post(self, url, json=None, **_kw):
        self.reports.append((url, json))
        return _Response(200, {"settled": True})


class _Bot:
    def __init__(self, error=None):
        self.sent = []
        self._error = error

    async def send_message(self, chat_id, text):
        if self._error is not None:
            raise self._error
        self.sent.append((chat_id, text))


async def _run(gateway, bot, *, reports=1, timeout=2.0):
    configure(SurfaceConfig(proactive_poll_interval_s=0.01))
    app = MagicMock()
    app.bot = bot
    with patch.object(tb, "http", gateway), \
            patch.object(tb, "COMMS_URL", "http://gw.test:8424"), \
            patch.object(tb.asyncio, "sleep", _fast_sleep):
        task = asyncio.ensure_future(tb._announcement_poll_source(app))
        deadline = asyncio.get_running_loop().time() + timeout
        while len(gateway.reports) < reports and \
                asyncio.get_running_loop().time() < deadline:
            await _real_sleep(0.01)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


_real_sleep = asyncio.sleep


async def _fast_sleep(_seconds):
    await _real_sleep(0)


NOTICE = {"request_id": "rq-1", "chat_id": "222", "text": "Requested by: bo"}


async def test_the_bot_asks_for_its_own_minds_notices_and_says_each_in_the_named_chat(
        monkeypatch) -> None:
    monkeypatch.setenv("MIND_ID", "m-bo")
    gateway, bot = _Gateway([NOTICE]), _Bot()

    await _run(gateway, bot)

    assert gateway.asked[0] == "http://gw.test:8424/minds/m-bo/announcements"
    assert bot.sent == [(222, "Requested by: bo")]
    assert gateway.reports == [(
        "http://gw.test:8424/minds/m-bo/announcements/rq-1/result",
        {"delivered": True, "detail": None})]


async def test_a_send_telegram_refuses_is_reported_with_telegrams_words(
        monkeypatch) -> None:
    """A chat that never opened this bot: Telegram refuses, and the gateway is
    told so, with why, rather than the failure being dropped."""
    monkeypatch.setenv("MIND_ID", "m-bo")
    gateway = _Gateway([NOTICE])
    bot = _Bot(error=Forbidden("Forbidden: bot was blocked by the user"))

    await _run(gateway, bot)

    (_url, report), = gateway.reports
    assert report["delivered"] is False
    assert "blocked by the user" in report["detail"]


async def test_a_send_that_keeps_failing_on_the_network_is_reported_after_its_retries(
        monkeypatch) -> None:
    monkeypatch.setenv("MIND_ID", "m-bo")
    monkeypatch.setattr(tb, "_DELIVER_BACKOFF_S", 0.0)
    gateway = _Gateway([NOTICE])
    bot = _Bot(error=NetworkError("Bad Gateway"))

    await _run(gateway, bot)

    (_url, report), = gateway.reports
    assert report["delivered"] is False and "Bad Gateway" in report["detail"]


async def test_one_malformed_item_does_not_cost_the_notices_after_it(
        monkeypatch) -> None:
    monkeypatch.setenv("MIND_ID", "m-bo")
    gateway, bot = _Gateway(["not a notice", NOTICE]), _Bot()

    await _run(gateway, bot)

    assert bot.sent == [(222, "Requested by: bo")]
