"""A message the bot received is never dropped silently.

Daniel, 2026-12-07: a name lookup failed at the instant the Telegram bot sent
the "…" an answer is streamed into. The bot dropped the message he had sent,
logged it as a passing network error, and told nobody ("did you get that last
message? you didn't respond").

Telegram, Discord and the gateway are faked, because that is where the process
stops being ours. The handlers and everything they call run for real.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from telegram.error import BadRequest, NetworkError

import hive_surfaces.discord_bot as db
import hive_surfaces.telegram_bot as tb

WORDS = "what Daniel typed while the network was down"


def _update():
    update = MagicMock()
    update.effective_user.id = 123
    update.effective_chat.id = 456
    update.effective_chat.type = "private"
    update.message.text = WORDS
    update.effective_chat.send_message = AsyncMock()
    update.get_bot.return_value.send_message = AsyncMock()
    return update


def _lock():
    lock = MagicMock()
    lock.locked = MagicMock(return_value=False)
    lock.__aenter__ = AsyncMock(return_value=None)
    lock.__aexit__ = AsyncMock(return_value=None)
    return lock


class _Gateway:
    """Records what the mind was handed."""

    def __init__(self):
        self.handed = []

    async def query_stream(self, *args, **kwargs):
        self.handed.append((args, kwargs))
        yield "an answer"


async def _text_arrives(monkeypatch, update, gateway, *, window):
    monkeypatch.setattr(tb, "_PLACEHOLDER_WINDOW_S", window)
    monkeypatch.setattr(tb, "_PLACEHOLDER_BACKOFF_S", 0.01)
    monkeypatch.setattr(tb, "_DELIVER_BACKOFF_S", 0.0)
    context = MagicMock()
    context.bot.username = "testbot"
    with (
        patch("hive_surfaces.telegram_bot._is_allowed_user", new=AsyncMock(return_value=True)),
        patch("hive_surfaces.telegram_bot.gateway", gateway),
        patch("hive_surfaces.telegram_bot.get_lock", return_value=_lock()),
    ):
        await tb.handle_text(update, context)
        await asyncio.gather(*tb._tellings)


def _lost_events(caplog):
    return [r for r in caplog.records
            if r.levelno >= logging.ERROR and "surface.message.lost" in r.getMessage()]


async def test_a_message_that_hits_a_passing_network_failure_still_reaches_the_mind(monkeypatch):
    update, gateway = _update(), _Gateway()
    update.message.reply_text = AsyncMock(side_effect=[
        NetworkError("httpx.ConnectError: [Errno -2] Name or service not known"),
        NetworkError("httpx.ConnectError: [Errno -2] Name or service not known"),
        AsyncMock(),
    ])

    await _text_arrives(monkeypatch, update, gateway, window=5.0)

    assert len(gateway.handed) == 1
    args, kwargs = gateway.handed[0]
    assert WORDS in list(args) + list(kwargs.values())


async def test_a_message_that_cannot_be_delivered_is_told_to_the_person_on_the_same_chat(
        monkeypatch):
    update, gateway = _update(), _Gateway()
    update.message.reply_text = AsyncMock(side_effect=NetworkError("Name or service not known"))

    await _text_arrives(monkeypatch, update, gateway, window=0.05)

    send = update.get_bot.return_value.send_message
    told = [call.kwargs for call in send.call_args_list]
    assert [k["chat_id"] for k in told] == [456]
    assert "Not delivered" in told[0]["text"]
    assert f'"{WORDS}"' in told[0]["text"]
    assert "send it again" in told[0]["text"]


async def test_a_message_that_is_lost_is_logged_as_an_error_not_a_passing_blip(
        monkeypatch, caplog):
    update, gateway = _update(), _Gateway()
    update.message.reply_text = AsyncMock(side_effect=NetworkError("Name or service not known"))

    with caplog.at_level(logging.INFO):
        await _text_arrives(monkeypatch, update, gateway, window=0.05)

    lost = _lost_events(caplog)
    assert len(lost) == 1
    assert lost[0].levelno == logging.ERROR


async def test_a_refusal_from_telegram_is_not_retried_as_if_it_were_the_network(monkeypatch):
    """BadRequest is a NetworkError in this library, and is Telegram saying no.
    It is answered the same way every time, so the person is told at once."""
    update, gateway = _update(), _Gateway()
    update.message.reply_text = AsyncMock(side_effect=BadRequest("Chat not found"))

    await _text_arrives(monkeypatch, update, gateway, window=5.0)

    assert update.message.reply_text.await_count == 1
    told = update.get_bot.return_value.send_message.call_args_list
    assert "BadRequest" in told[0].kwargs["text"]


class _Channel:
    def __init__(self, fail_first=0):
        self.id = 77
        self.sent = []
        self._fail = fail_first

    async def send(self, text):
        if self._fail > 0:
            self._fail -= 1
            raise aiohttp.ClientConnectionError("Name or service not known")
        self.sent.append(text)


def _discord_message(replies):
    message = MagicMock()
    message.channel = _Channel()
    message.reply = AsyncMock(side_effect=replies)
    return message


def _reply(message):
    return lambda: message.reply("\u2026")


def _fast(monkeypatch, window):
    monkeypatch.setattr(db, "_PLACEHOLDER_WINDOW_S", window)
    monkeypatch.setattr(db, "_PLACEHOLDER_BACKOFF_S", 0.01)
    monkeypatch.setattr(db, "_NOTICE_INTERVAL_S", 0.01)


async def test_on_discord_the_answer_is_opened_once_a_passing_failure_has_passed(monkeypatch):
    _fast(monkeypatch, 5.0)
    opened = MagicMock()
    message = _discord_message([OSError("Name or service not known"),
                                aiohttp.ClientConnectionError("reset"), opened])

    assert await db._open_answer(_reply(message), message.channel, 77, WORDS) is opened


async def test_on_discord_a_message_that_cannot_be_delivered_is_told_and_logged_as_an_error(
        monkeypatch, caplog):
    _fast(monkeypatch, 0.05)
    message = _discord_message(OSError("Name or service not known"))
    message.channel = _Channel(fail_first=2)

    with caplog.at_level(logging.INFO):
        opened = await db._open_answer(_reply(message), message.channel, 77, WORDS)
        await asyncio.gather(*db._notices)

    assert opened is None
    assert len(message.channel.sent) == 1
    assert "Not delivered" in message.channel.sent[0]
    assert f'"{WORDS}"' in message.channel.sent[0]
    assert len(_lost_events(caplog)) == 1


async def test_a_send_that_hangs_is_given_up_inside_the_window_and_the_message_reported_lost(
        monkeypatch):
    """A network that hangs rather than fails: one attempt must not outlast the
    window, with the chat's lock held and the service given twenty seconds to
    stop."""
    update, gateway = _update(), _Gateway()

    async def hang(*args, **kwargs):
        await asyncio.sleep(30)

    update.message.reply_text = hang
    monkeypatch.setattr(tb, "_PLACEHOLDER_ATTEMPT_S", 0.05)

    started = asyncio.get_event_loop().time()
    await _text_arrives(monkeypatch, update, gateway, window=0.2)

    assert asyncio.get_event_loop().time() - started < 2.0
    told = update.get_bot.return_value.send_message.call_args_list
    assert "Not delivered" in told[0].kwargs["text"]


async def test_a_slash_command_sent_to_the_mind_is_retried_like_any_other_message(monkeypatch):
    update, gateway = _update(), _Gateway()
    update.message.text = "/remember " + WORDS
    update.message.reply_text = AsyncMock(side_effect=[
        NetworkError("Name or service not known"), AsyncMock()])
    monkeypatch.setattr(tb, "_PLACEHOLDER_BACKOFF_S", 0.01)
    context = MagicMock()
    context.bot.username = "testbot"
    with (
        patch("hive_surfaces.telegram_bot._is_allowed_user", new=AsyncMock(return_value=True)),
        patch("hive_surfaces.telegram_bot.gateway", gateway),
        patch("hive_surfaces.telegram_bot.get_lock", return_value=_lock()),
    ):
        await tb.handle_unknown_command(update, context)

    assert len(gateway.handed) == 1
    args, kwargs = gateway.handed[0]
    assert "/remember " + WORDS in list(args) + list(kwargs.values())
