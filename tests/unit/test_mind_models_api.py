"""What a mind reports it may run.

The picker and the permission have to be the same fact, so every test drives
``build_catalog`` with a faked HTTP boundary rather than stubbing the fetch:
*which credential goes on the wire, to which endpoint* is the entire point,
and a test that stubbed the fetch would pass whatever key was presented.
"""

from __future__ import annotations

import json

import pytest
import yaml

from core import mind_key
from minds import models_api

CLAUDE_ROWS = {
    "data": [
        {"id": "claude-opus-5", "label": "Opus 5", "provider": "anthropic",
         "provider_label": "Anthropic"},
        {"id": "qwen35-131k", "label": "Qwen 3.5 9B (local, 131k)",
         "provider": "ollama", "provider_label": "Ollama"},
    ]
}
CODEX_ROWS = {
    "data": [
        {"id": "gpt-5.4", "label": "gpt-5.4", "provider": "openai",
         "provider_label": "OpenAI"},
    ]
}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status = payload, status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self._payload


class _Session:
    def __init__(self, routes, headers, seen):
        self._routes, self._headers, self._seen = routes, headers or {}, seen

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self._seen.append((url, self._headers.get("Authorization", "")))
        for suffix, outcome in self._routes.items():
            if url.endswith(suffix):
                if isinstance(outcome, Exception):
                    raise outcome
                return _Resp(outcome)
        return _Resp({}, 404)


@pytest.fixture
def wire(monkeypatch):
    seen: list[tuple[str, str]] = []

    def install(routes):
        def factory(*args, headers=None, **kwargs):
            return _Session(routes, headers, seen)

        monkeypatch.setattr(models_api.aiohttp, "ClientSession", factory)
        return seen

    return install


@pytest.fixture
def runtime_file(tmp_path, monkeypatch):
    def write(harness="claude_cli", provider="anthropic", env=None):
        path = tmp_path / "runtime.yaml"
        path.write_text(
            yaml.safe_dump(
                {"name": "m", "harness": harness, "provider": provider,
                 "default_model": "claude-opus-5", "env": env or {}}
            )
        )
        # A real mind's key arrives in its process environment; clear the
        # host's so a stray value cannot stand in for the mind's own.
        for var in ("INFERENCE_PROXY_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
                    "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "MIND_PROXY_KEY"):
            monkeypatch.delenv(var, raising=False)
        # Story 1172: the recorded-list channel — the hive's list written
        # beside the key, naming the addresses the mind names, and the
        # mind's own key in the environment so the listing's check passes
        # here as it does on a hive that wrote the list. The key file holds
        # the same key the env block carries, so the listing's refresh
        # re-applies nothing over the test's own credentials.
        key = next((str((env or {}).get(name) or "").strip()
                    for name in models_api._KEY_VARS
                    if str((env or {}).get(name) or "").strip()), "")
        recorded = [str((env or {}).get(name) or "").strip()
                    for name in mind_key.INFERENCE_ADDRESS_NAMES
                    if str((env or {}).get(name) or "").strip()]
        key_folder = tmp_path / "mind-key"
        key_folder.mkdir(parents=True, exist_ok=True)
        (key_folder / "key").write_text(key)
        (key_folder / mind_key.RECORDED_INFERENCE_FILE).write_text(
            json.dumps({"addresses": recorded}))
        monkeypatch.setenv("MIND_KEY_FILE", str(key_folder / "key"))
        monkeypatch.setenv("MIND_KEY", key)
        return path

    return write


@pytest.mark.asyncio
async def test_the_listing_is_fetched_with_this_minds_own_proxy_key(wire, runtime_file):
    """The proxy filters by key, so the key decides what the picker offers."""
    seen = wire({"/v1/models?harness=claude": CLAUDE_ROWS})
    path = runtime_file(env={
        "ANTHROPIC_BASE_URL": "http://proxy:8899",
        "ANTHROPIC_AUTH_TOKEN": "hmp-ada",
    })

    await models_api.build_catalog(path)

    assert seen == [("http://proxy:8899/v1/models?harness=claude", "Bearer hmp-ada")]


@pytest.mark.asyncio
async def test_a_codex_mind_is_listed_the_shape_its_harness_speaks(wire, runtime_file):
    """The listing is filtered to the harness, so a codex mind names codex."""
    seen = wire({"/v1/models?harness=codex": CODEX_ROWS})
    path = runtime_file(harness="codex_cli", env={
        "INFERENCE_PROXY_URL": "http://proxy:8899",
        "OPENAI_API_KEY": "hmp-nagatha",
    })

    rows = await models_api.build_catalog(path)

    assert seen[0][0] == "http://proxy:8899/v1/models?harness=codex"
    assert [r["name"] for r in rows] == ["gpt-5.4"]


@pytest.mark.asyncio
async def test_a_dsh_mind_names_its_own_harness_rather_than_borrowing_codexs(
    wire, runtime_file
):
    """dsh speaks every wire, so the proxy offers it everything — but only
    when asked as dsh. Asked as codex, it would lose every Claude model."""
    seen = wire({"/v1/models?harness=dsh": CLAUDE_ROWS})
    path = runtime_file(harness="dsh_cli", env={
        "INFERENCE_PROXY_URL": "http://proxy:8899",
        "OPENAI_API_KEY": "hmp-bob",
    })

    rows = await models_api.build_catalog(path)

    assert seen[0][0] == "http://proxy:8899/v1/models?harness=dsh"
    assert [r["name"] for r in rows] == ["claude-opus-5", "qwen35-131k"]


@pytest.mark.asyncio
async def test_each_row_carries_the_label_and_the_provider_hosting_it(
    wire, runtime_file
):
    """A picker shows the label, saves the name, and groups by provider."""
    wire({"/v1/models?harness=claude": CLAUDE_ROWS})
    path = runtime_file(env={
        "ANTHROPIC_BASE_URL": "http://proxy:8899",
        "ANTHROPIC_AUTH_TOKEN": "hmp-ada",
    })

    rows = {row["name"]: row for row in await models_api.build_catalog(path)}

    assert rows["claude-opus-5"]["label"] == "Opus 5"
    assert rows["claude-opus-5"]["provider"] == "anthropic"
    assert rows["qwen35-131k"]["provider"] == "ollama"
    assert rows["qwen35-131k"]["provider_label"] == "Ollama"


@pytest.mark.asyncio
async def test_an_unreachable_proxy_yields_nothing_rather_than_raising(
    wire, runtime_file
):
    """The console needs an empty list to report on, not a 502 to swallow."""
    wire({"/v1/models?harness=claude": RuntimeError("connection refused")})
    path = runtime_file(env={
        "ANTHROPIC_BASE_URL": "http://proxy:8899",
        "ANTHROPIC_AUTH_TOKEN": "hmp-ada",
    })

    assert await models_api.build_catalog(path) == []


@pytest.mark.asyncio
async def test_each_row_carries_the_effort_levels_the_proxy_declares(wire, runtime_file):
    """The effort picker draws from the mind's list, so the levels have to
    survive the relay — in the proxy's order, and empty where it has none."""
    wire({"/v1/models?harness=claude": {"data": [
        {"id": "claude-opus-5", "effort_levels": ["low", "medium", "high", "max"]},
        {"id": "qwen35-131k", "effort_levels": []},
        {"id": "older-proxy-row"},
    ]}})
    path = runtime_file(env={
        "ANTHROPIC_BASE_URL": "http://proxy:8899",
        "ANTHROPIC_AUTH_TOKEN": "hmp-ada",
    })

    rows = {row["name"]: row for row in await models_api.build_catalog(path)}

    assert rows["claude-opus-5"]["effort_levels"] == ["low", "medium", "high", "max"]
    assert rows["qwen35-131k"]["effort_levels"] == []
    assert rows["older-proxy-row"]["effort_levels"] == []


@pytest.mark.asyncio
async def test_whether_a_model_reads_images_is_relayed_in_three_states(wire, runtime_file):
    """Yes, no, and unknown. Unknown must not arrive as "no" — that would hand
    over every conversation switched to a model nobody has classified — nor
    as "yes" for one that holds pictures it cannot read."""
    wire({"/v1/models?harness=dsh": {"data": [
        {"id": "sees", "accepts_images": True},
        {"id": "blind", "accepts_images": False},
        {"id": "unclassified"},
    ]}})
    path = runtime_file(harness="dsh_cli", env={
        "INFERENCE_PROXY_URL": "http://proxy:8899", "MIND_PROXY_KEY": "hmp-cypher"})

    rows = await models_api.build_catalog(path)

    assert [(r["name"], r["accepts_images"]) for r in rows] == [
        ("sees", True), ("blind", False), ("unclassified", None)]


@pytest.mark.asyncio
async def test_proxy_rotation_shares_do_not_replace_the_minds_default(wire, runtime_file):
    """The proxy owns capacity, while an absent mind preference means 100%."""
    wire({"/v1/models?harness=dsh": {"data": [
        {"id": "declared", "context_window": 131_072, "rotation_threshold_percent": 40},
        {"id": "undeclared", "context_window": 131_072},
        {"id": "zero", "rotation_threshold_percent": 0},
        {"id": "whole", "rotation_threshold_percent": 100},
        {"id": "word", "rotation_threshold_percent": "40"},
        {"id": "flag", "rotation_threshold_percent": True},
    ]}})
    path = runtime_file(harness="dsh_cli", env={
        "INFERENCE_PROXY_URL": "http://proxy:8899", "MIND_PROXY_KEY": "hmp-cypher"})

    rows = await models_api.build_catalog(path)
    sizing = await models_api.model_sizing(path, "dsh", "declared")

    assert [(r["name"], r["rotation_threshold_percent"]) for r in rows] == [
        ("declared", 100), ("undeclared", 100), ("zero", 100), ("whole", 100),
        ("word", 100), ("flag", 100)]
    assert sizing == (131_072, 100)


@pytest.mark.asyncio
async def test_the_minds_saved_percentage_replaces_proxy_rotation_metadata(
    wire, runtime_file,
):
    wire({"/v1/models?harness=claude": {"data": [
        {"id": "model-a", "context_window": 100_000,
         "rotation_threshold_percent": 20},
        {"id": "model-b", "context_window": 200_000,
         "rotation_threshold_percent": 30},
    ]}})
    path = runtime_file(env={
        "ANTHROPIC_BASE_URL": "http://proxy:8899",
        "ANTHROPIC_AUTH_TOKEN": "hmp-ada",
    })
    path.write_text(path.read_text() + "rotation_threshold_percent: 40\n")

    rows = await models_api.build_catalog(path, harness="claude")
    sizing = await models_api.model_sizing(path, "claude", "model-b")

    assert [row["rotation_threshold_percent"] for row in rows] == [40, 40]
    assert sizing == (200_000, 40)


@pytest.mark.asyncio
async def test_invalid_proxy_context_capacities_are_unknown_at_the_parser(
    wire, runtime_file,
):
    values = [True, False, 0, -1, 100_000.5, "100000", 100_000]
    wire({"/v1/models?harness=claude": {"data": [
        {"id": f"row-{index}", "context_window": value}
        for index, value in enumerate(values)
    ]}})
    path = runtime_file(env={
        "ANTHROPIC_BASE_URL": "http://proxy:8899",
        "ANTHROPIC_AUTH_TOKEN": "hmp-ada",
    })
    path.write_text(path.read_text() + "rotation_threshold_percent: 40\n")

    rows = await models_api.build_catalog(path, harness="claude")
    sizing = {
        f"row-{index}": await models_api.model_sizing(path, "claude", f"row-{index}")
        for index in range(len(values))
    }

    assert [row["context_window"] for row in rows] == [None] * 6 + [100_000]
    assert sizing == {f"row-{index}": (None if index < 6 else 100_000, 40)
                      for index in range(len(values))}
