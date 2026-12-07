"""A voice server runs the in-repo surfaces at a named version (story 935).

The heavy speech libraries are mocked so the module imports without a GPU; the
version check, the start-up and the health answer are the real ones.
"""

import sys
from unittest.mock import MagicMock, patch

import pytest


def _can_import(name: str) -> bool:
    try:
        __import__(name)
        return True
    except ImportError:
        return False


_NEED_PYDANTIC_MOCK = not _can_import("pydantic")


@pytest.fixture(autouse=True)
def _mock_voice_server_deps(monkeypatch):
    """Mock heavy deps and force the Kokoro engine before import."""
    np_mock = MagicMock()
    np_mock.float32 = "float32"
    np_mock.ndarray = type("ndarray", (), {})
    monkeypatch.setitem(sys.modules, "numpy", np_mock)

    torch_mock = MagicMock()
    torch_mock.cuda.is_available.return_value = False
    torch_mock.is_tensor.return_value = True
    monkeypatch.setitem(sys.modules, "torch", torch_mock)

    monkeypatch.setitem(sys.modules, "torchaudio", MagicMock())
    monkeypatch.setitem(sys.modules, "faster_whisper", MagicMock())
    monkeypatch.setitem(sys.modules, "soundfile", MagicMock())

    # Mock the kokoro package so importing/loading never touches real weights.
    kokoro_mod = MagicMock()
    monkeypatch.setitem(sys.modules, "kokoro", kokoro_mod)

    if _NEED_PYDANTIC_MOCK:
        pydantic_mock = MagicMock()
        pydantic_mock.BaseModel = type("BaseModel", (), {})
        monkeypatch.setitem(sys.modules, "pydantic", pydantic_mock)
        monkeypatch.setitem(sys.modules, "pydantic_core", MagicMock())
        fastapi_mock = MagicMock()
        monkeypatch.setitem(sys.modules, "fastapi", fastapi_mock)
        monkeypatch.setitem(sys.modules, "fastapi.responses", MagicMock())

    # Force the Kokoro engine — _TTS_ENGINE is read at import time.
    monkeypatch.setenv("TTS_ENGINE", "kokoro")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")

    for mod_name in list(sys.modules.keys()):
        if "voice_server" in mod_name:
            del sys.modules[mod_name]


def _import_voice_server():
    with patch("ctypes.CDLL", side_effect=OSError("no GPU")):
        for mod_name in list(sys.modules.keys()):
            if "voice_server" in mod_name:
                del sys.modules[mod_name]
        import voice.voice_server as vs
        return vs


def _start(vs):
    import asyncio

    from voice.kokoro_pipelines import KokoroPipelines

    vs._KOKORO_PIPELINES = KokoroPipelines("a", factory=lambda code, model=None: MagicMock())
    vs._kokoro_loaded = False
    asyncio.run(vs.startup())


def test_a_voice_server_on_another_surfaces_version_than_the_release_names_refuses_to_start(
        monkeypatch) -> None:
    from surfaces import version

    vs = _import_voice_server()
    monkeypatch.setenv(version.EXPECT_ENV, "0.0.1-not-this")

    with pytest.raises(version.WrongVersion, match="was not rebuilt"):
        _start(vs)
    assert vs._kokoro_loaded is False  # stopped before any model was loaded


def test_a_voice_server_logs_the_surfaces_version_it_starts_on(monkeypatch, caplog) -> None:
    import logging

    from surfaces import version

    vs = _import_voice_server()
    monkeypatch.setenv(version.EXPECT_ENV, version.installed_version())
    caplog.set_level(logging.INFO)

    _start(vs)

    assert f"voice server starting on hive-surfaces {version.installed_version()}" in caplog.text
    assert vs._kokoro_loaded is True


def test_a_voice_server_with_no_expected_version_says_it_only_reported_it(
        monkeypatch, caplog) -> None:
    import logging

    from surfaces import version

    vs = _import_voice_server()
    monkeypatch.delenv(version.EXPECT_ENV, raising=False)
    caplog.set_level(logging.INFO)

    _start(vs)

    assert any(version.EXPECT_ENV in r.getMessage() and "not checked" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)


def test_a_refused_listing_is_logged_at_error_naming_the_callers_key_and_again_after_another_callers_good_read(
        caplog) -> None:
    import logging
    import urllib.error

    vs = _import_voice_server()
    now = [0.0]

    def listing(url, token, timeout):
        if token == "refused-key":
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)
        return [{"name": "cypher", "voice": "bm_george"}]

    caller = ["refused-key"]
    resolver = vs.MindVoiceResolver("http://comms", lambda: caller[0], fetch=listing,
                                    clock=lambda: now[0], ttl_seconds=30.0)
    caplog.set_level(logging.INFO)

    resolver.resolve("cypher", env_map={}, default="af_heart")
    caller[0] = "good-key"
    assert resolver.resolve("cypher", env_map={}, default="af_heart") == "bm_george"
    now[0] = 31.0
    caller[0] = "refused-key"
    resolver.resolve("cypher", env_map={}, default="af_heart")

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 2
    assert all("401" in m and "caller" in m for m in errors)
    assert not any("voice server's key" in m for m in errors)


def test_a_refused_request_that_carried_no_key_is_logged_as_carrying_none(caplog) -> None:
    import logging
    import urllib.error

    vs = _import_voice_server()

    def listing(url, token, timeout):
        raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, None)

    resolver = vs.MindVoiceResolver("http://comms", lambda: "", fetch=listing,
                                    clock=lambda: 0.0, ttl_seconds=30.0)
    caplog.set_level(logging.INFO)

    resolver.resolve("cypher", env_map={}, default="af_heart")

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "no key" in errors[0] and "401" in errors[0]
    assert "refused the key" not in errors[0]
