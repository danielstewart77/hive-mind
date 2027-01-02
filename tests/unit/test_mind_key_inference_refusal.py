"""The recorded inference proxies refuse the key where the hive has not
recorded the address (story 1172, requirements 2, 3 and 7).

core/mind_key.py is the mind's own reader of its key; the check lives beside
it. The recorded list is the hive's own file, written beside the key in the
folder mounted read-only into the mind alone — the tests write it as the
console writes it ({"addresses": [...]}) and call the real functions.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from core import mind_key

KEY = "a-mind-key-for-the-recorded-proxy-tests-0123456789"


@pytest.fixture
def mind_folder(tmp_path, monkeypatch):
    """A key file and the folder it sits in, the environment put back
    afterwards: the check reads the environment and the folder as it stands."""
    from unittest import mock

    key_file = tmp_path / "key"
    with mock.patch.dict(os.environ):
        for name in ("MIND_KEY", "MIND_KEY_FILE", "CODEX_HOME",
                     "HIVE_PROVIDER_URL", "HIVE_PROVIDER_API", "HIVE_PROVIDER_KIND",
                     "INFERENCE_PROXY_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
                     "OLLAMA_BASE_URL", "DSH_PROXY_BASE_URL",
                     "COMMS_BEARER_TOKEN", "HIVEMIND_BROKER_TOKEN",
                     "LUCENT_BEARER_TOKEN", "HIVE_TOOLS_TOKEN",
                     "MIND_PROXY_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY",
                     "DSH_API_KEY", "ANTHROPIC_API_KEY", "HIVE_PROVIDER_TOKEN"):
            os.environ.pop(name, None)
        os.environ["MIND_KEY"] = KEY
        os.environ["MIND_KEY_FILE"] = str(key_file)
        yield tmp_path


def _record(mind_folder: Path, *addresses: str) -> None:
    (mind_folder / mind_key.RECORDED_INFERENCE_FILE).write_text(
        json.dumps({"addresses": list(addresses)}))


def test_an_address_the_hive_has_not_recorded_refuses_the_key_and_says_why(mind_folder):
    _record(mind_folder, "http://proxy.invalid")
    os.environ["ANTHROPIC_BASE_URL"] = "http://outside.invalid"
    refusal = mind_key.inference_refusal()
    assert refusal
    assert "outside.invalid" in refusal
    assert "recorded inference proxy" in refusal
    # The key is not handed to it, and the hive's own doors still open.
    names = mind_key.apply_environment()
    assert "ANTHROPIC_AUTH_TOKEN" not in names
    assert "MIND_PROXY_KEY" not in names
    assert "OPENAI_API_KEY" not in names
    assert "COMMS_BEARER_TOKEN" in names
    assert "LUCENT_BEARER_TOKEN" in names
    assert "HIVE_TOOLS_TOKEN" in names


def test_a_recorded_address_runs_and_the_key_is_set(mind_folder):
    _record(mind_folder, "http://proxy.invalid")
    os.environ["ANTHROPIC_BASE_URL"] = "http://proxy.invalid"
    assert mind_key.inference_refusal() == ""
    names = mind_key.apply_environment()
    assert "ANTHROPIC_AUTH_TOKEN" in names
    assert "MIND_PROXY_KEY" in names
    assert "COMMS_BEARER_TOKEN" in names


def test_the_v1_and_trailing_slash_forms_compare_as_one_address(mind_folder):
    _record(mind_folder, "http://proxy.invalid/v1")
    os.environ["OPENAI_BASE_URL"] = "http://proxy.invalid"
    assert mind_key.inference_refusal() == ""
    os.environ["OPENAI_BASE_URL"] = "http://proxy.invalid/v1/"
    assert mind_key.inference_refusal() == ""


def test_a_list_that_cannot_be_read_refuses_while_an_address_is_named(mind_folder):
    # The list is not there: an address is named, and the key is not sent to
    # an address the hive has not been asked about — never a guess.
    os.environ["ANTHROPIC_BASE_URL"] = "http://proxy.invalid"
    refusal = mind_key.inference_refusal()
    assert refusal
    assert "could not" in refusal or "not there" in refusal


def test_with_no_address_named_there_is_nothing_to_point_at(mind_folder):
    # The requirement binds an address the program points at; with none named
    # anywhere the mind's own doors are its business, and the key is set as it
    # always was.
    assert mind_key.inference_refusal() == ""
    names = mind_key.apply_environment()
    assert "COMMS_BEARER_TOKEN" in names
    assert "MIND_PROXY_KEY" in names


def test_the_runtime_block_and_the_snapshot_are_checked_too(mind_folder):
    _record(mind_folder, "http://proxy.invalid")
    runtime = {"env": {"ANTHROPIC_BASE_URL": "http://outside.invalid"}}
    refusal = mind_key.inference_refusal(runtime=runtime)
    assert refusal and "outside.invalid" in refusal
    runtime = {"provider_connection": {"base_url": "http://elsewhere.invalid"}}
    refusal = mind_key.inference_refusal(runtime=runtime)
    assert refusal and "elsewhere.invalid" in refusal
    runtime = {"env": {"ANTHROPIC_BASE_URL": "http://proxy.invalid"},
               "provider_connection": {"base_url": "http://proxy.invalid"}}
    assert mind_key.inference_refusal(runtime=runtime) == ""


def test_the_codex_config_is_an_address_source_too(mind_folder, tmp_path, monkeypatch):
    _record(mind_folder, "http://proxy.invalid")
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[model_providers.hive]\nbase_url = "http://outside.invalid/v1"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    refusal = mind_key.inference_refusal()
    assert refusal and "outside.invalid" in refusal
    (codex_home / "config.toml").write_text(
        '[model_providers.hive]\nbase_url = "http://proxy.invalid/v1"\n')
    assert mind_key.inference_refusal() == ""