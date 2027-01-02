"""runtime.yaml is a mind's durable configuration, read and written here.

The console configures every mind the same way — over HTTP against these
routes — whether the mind runs in this stack or on another host, so the
containerized harnesses mount them too.
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import os
import queue
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import mind_key
from minds import runtime_api

RUNTIME = """\
# A mind's runtime configuration.
name: example
mind_id: 565e5a66-d20c-4266-872a-3268c4c894fc
gateway_url: http://example:8420
remote: false

harness: claude_cli
provider: anthropic
# The model every new conversation starts on.
default_model: sonnet
resume_policy: always
"""


class _ProcessProxy(ThreadingHTTPServer):
    """A real local model-listing boundary for spawned route writers."""

    def __init__(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b'{"data":[{"id":"model-b","context_window":200000}]}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        super().__init__(("127.0.0.1", 0), Handler)


def _prepare_spawn_from_current_test_source() -> tuple[object, object, list[str]]:
    """Keep collection-time path pollution out of a fresh route-worker child."""
    source_root = Path(__file__).resolve().parents[2]
    polluted_comms = (source_root / "nervous-system" / "comms").resolve()
    previous_path = sys.path[:]
    sys.path[:] = [
        str(source_root),
        *(entry for entry in previous_path
          if Path(entry or ".").resolve() not in {source_root, polluted_comms}),
    ]
    main_module = sys.modules["__main__"]
    previous_main_file = getattr(main_module, "__file__", None)
    main_module.__file__ = str(Path(__file__).resolve())
    return main_module, previous_main_file, previous_path


def _restore_spawn_source(
    main_module: object, previous_main_file: object, previous_path: list[str],
) -> None:
    sys.path[:] = previous_path
    if previous_main_file is None:
        delattr(main_module, "__file__")
    else:
        main_module.__file__ = previous_main_file


def _overlapping_route_writer(
    runtime_name: str,
    proxy_url: str,
    source_root_name: str,
    position: str,
    action: str,
    first_release,
    second_release,
    phases,
    outcomes,
) -> None:
    """Run one real route request in its own interpreter/process."""
    import secrets as standard_secrets

    from minds import runtime_api as process_runtime_api

    runtime_path = Path(runtime_name).resolve()
    source_root = Path(source_root_name).resolve()
    expected_test = source_root / "tests" / "unit" / "test_runtime_api.py"
    if Path(__file__).resolve() != expected_test:
        raise RuntimeError(f"spawned worker loaded {__file__}, not {expected_test}")
    if not Path(process_runtime_api.__file__).resolve().is_relative_to(source_root):
        raise RuntimeError(f"spawned worker loaded runtime API outside {source_root}")
    if not Path(standard_secrets.__file__).resolve().is_relative_to(
        Path(os.__file__).resolve().parent
    ):
        raise RuntimeError(f"spawned worker loaded non-stdlib secrets: {standard_secrets.__file__}")
    os.environ["MIND_KEY"] = "separate-process-token"
    os.environ["INFERENCE_PROXY_URL"] = proxy_url
    os.environ["MIND_PROXY_KEY"] = "separate-process-proxy-key"
    real_replace = process_runtime_api.os.replace

    def observed_replace(source, destination):
        if Path(destination).resolve() == runtime_path:
            phases.put(("replace", position))
            release = first_release if position == "first" else second_release
            if not release.wait(15):
                raise TimeoutError(f"{position} writer was not released")
        return real_replace(source, destination)

    process_runtime_api.os.replace = observed_replace
    if process_runtime_api.fcntl is not None:
        real_flock = process_runtime_api.fcntl.flock

        def observed_flock(descriptor, operation):
            if operation & process_runtime_api.fcntl.LOCK_EX:
                phases.put(("flock", position))
            return real_flock(descriptor, operation)

        process_runtime_api.fcntl.flock = observed_flock

    app = FastAPI()
    process_runtime_api.install_runtime_routes(
        app, path=runtime_path, mind_id="mind-1", log=logging.getLogger("test")
    )
    with TestClient(app, raise_server_exceptions=False) as client:
        if action == "model":
            response = client.patch(
                "/runtime",
                json={"default_model": "model-b", "provider": "proxy"},
                headers={"Authorization": "Bearer separate-process-token"},
            )
        else:
            response = client.patch(
                "/runtime/settings",
                json={"settings": {"rotation_threshold_percent": 40}},
                headers={"Authorization": "Bearer separate-process-token"},
            )
    outcomes.put((position, action, response.status_code, response.text))


def _await_phase(phases, expected: tuple[str, str]) -> None:
    """Receive a real boundary observation without making it the oracle."""
    observed = []
    while True:
        try:
            phase = phases.get(timeout=15)
        except queue.Empty as exc:
            raise AssertionError(f"timed out awaiting {expected}; observed {observed}") from exc
        observed.append(phase)
        if phase == expected:
            return


def _await_one_of(phases, expected: set[tuple[str, str]]) -> tuple[str, str]:
    observed = []
    while True:
        try:
            phase = phases.get(timeout=15)
        except queue.Empty as exc:
            raise AssertionError(f"timed out awaiting one of {expected}; observed {observed}") from exc
        observed.append(phase)
        if phase in expected:
            return phase


@pytest.fixture()
def runtime_file(tmp_path):
    path = tmp_path / "runtime.yaml"
    path.write_text(RUNTIME)
    return path


class TestLoad:
    def test_reads_the_file(self, runtime_file):
        assert runtime_api.load_runtime(runtime_file)["default_model"] == "sonnet"

    def test_public_view_drops_unlisted_fields(self, runtime_file):
        runtime_file.write_text(RUNTIME + "internal_note: not for the console\n")
        public = runtime_api.public_runtime(runtime_file)
        assert "internal_note" not in public
        assert public["harness"] == "claude_cli"

    def test_missing_file_raises(self, tmp_path):
        with pytest.raises(ValueError):
            runtime_api.load_runtime(tmp_path / "absent.yaml")


class TestUpdateRuntimeFields:
    def test_writes_the_new_model(self, runtime_file):
        assert (
            runtime_api.update_runtime_fields(runtime_file, {"default_model": "opus"})["default_model"]
            == "opus"
        )
        assert runtime_api.load_runtime(runtime_file)["default_model"] == "opus"

    def test_preserves_comments_and_other_fields(self, runtime_file):
        runtime_api.update_runtime_fields(runtime_file, {"default_model": "opus"})
        text = runtime_file.read_text()
        assert "# The model every new conversation starts on." in text
        assert "resume_policy: always" in text

    def test_accepts_an_ollama_tag(self, runtime_file):
        model = "qwen3:30b-a3b-instruct-2507-q4_K_M"
        assert (
            runtime_api.update_runtime_fields(runtime_file, {"default_model": model})["default_model"]
            == model
        )

    @pytest.mark.parametrize("model", ["", "opus; rm -rf /", "opus\nname: evil"])
    def test_rejects_an_unusable_model_name(self, runtime_file, model):
        with pytest.raises(ValueError):
            runtime_api.update_runtime_fields(runtime_file, {"default_model": model})
        assert runtime_api.load_runtime(runtime_file)["default_model"] == "sonnet"

    def test_writes_the_provider_alongside_the_model(self, runtime_file):
        """One write, so a mind never holds a provider that lacks its model."""
        saved = runtime_api.update_runtime_fields(
            runtime_file, {"provider": "ollama", "default_model": "qwen35-131k"}
        )
        assert (saved["provider"], saved["default_model"]) == ("ollama", "qwen35-131k")
        reloaded = runtime_api.load_runtime(runtime_file)
        assert (reloaded["provider"], reloaded["default_model"]) == (
            "ollama",
            "qwen35-131k",
        )

    def test_refuses_a_field_outside_the_writable_set(self, runtime_file):
        with pytest.raises(ValueError):
            runtime_api.update_runtime_fields(runtime_file, {"gateway_url": "http://x"})
        assert runtime_api.load_runtime(runtime_file)["gateway_url"] == (
            "http://example:8420"
        )

    def test_leaves_no_write_temporary_files_behind(self, runtime_file):
        runtime_api.update_runtime_fields(runtime_file, {"default_model": "opus"})
        assert {p.name for p in runtime_file.parent.iterdir()} == {
            "runtime.yaml",
            ".runtime.yaml.lock",
        }


class TestRegistrationPayload:
    def test_describes_the_broker_row(self, runtime_file):
        payload = runtime_api.registration_payload(runtime_file)
        assert payload == {
            "mind_id": "565e5a66-d20c-4266-872a-3268c4c894fc",
            "name": "example",
            "gateway_url": "http://example:8420",
            "model": "sonnet",
            "harness": "claude_cli",
        }

    def test_carries_the_owner_runtime_yaml_names(self, runtime_file):
        """Comms refuses a mind it has never seen unless it names its owner."""
        runtime_file.write_text(runtime_file.read_text() + "owner: sloan\n")
        assert runtime_api.registration_payload(runtime_file)["owner"] == "sloan"

    def test_tracks_an_edit(self, runtime_file):
        runtime_api.update_runtime_fields(runtime_file, {"default_model": "opus"})
        assert runtime_api.registration_payload(runtime_file)["model"] == "opus"

    def test_incomplete_file_raises_rather_than_registering_a_half_mind(
        self, runtime_file
    ):
        runtime_file.write_text("name: example\ndefault_model: opus\n")
        with pytest.raises(ValueError) as exc:
            runtime_api.registration_payload(runtime_file)
        assert "mind_id" in str(exc.value)


class _Listing:
    """The inference proxy's model listing, at the HTTP boundary."""

    def __init__(self, rows):
        self.rows = rows

    def __call__(self, *args, **kwargs):
        rows = self.rows

        class _Resp:
            status = 200

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def json(self):
                return {"data": rows}

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def get(self, url, **kw):
                return _Resp()

        return _Session()


#: Every model these routes are asked to write, as the proxy lists it. A model
#: with no window cannot be picked, so each one carries the window it holds.
LISTED = [{"id": "opus", "context_window": 1_000_000},
          {"id": "qwen35-131k", "context_window": 131_072}]


@pytest.fixture()
def listing(monkeypatch):
    from minds import models_api

    for var in ("INFERENCE_PROXY_URL", "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
                "MIND_PROXY_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.test")
    monkeypatch.setenv("MIND_PROXY_KEY", "hmp-test")
    fake = _Listing(list(LISTED))
    monkeypatch.setattr(models_api.aiohttp, "ClientSession", fake)
    return fake


@pytest.fixture()
def client(runtime_file, monkeypatch, listing, tmp_path):
    monkeypatch.setenv("MIND_KEY", "s3cret")
    # Story 1172: the recorded-list channel — the hive's list written beside
    # the key, naming the suite's proxy, so the route's model-window check
    # (which reads the listing through the mind's own recorded-list check)
    # passes here as it does on a hive that wrote the list. The key file
    # holds the same key the environment carries, so nothing re-applies
    # over the test's own credential.
    key_folder = tmp_path / "mind-key"
    key_folder.mkdir(parents=True, exist_ok=True)
    (key_folder / "key").write_text("s3cret")
    (key_folder / mind_key.RECORDED_INFERENCE_FILE).write_text(
        json.dumps({"addresses": ["http://proxy.test"]}))
    monkeypatch.setenv("MIND_KEY_FILE", str(key_folder / "key"))
    app = FastAPI()
    import logging

    runtime_api.install_runtime_routes(
        app, path=runtime_file, mind_id="mind-1", log=logging.getLogger("test")
    )
    return TestClient(app, raise_server_exceptions=False)


class TestRoutes:
    def test_get_reports_the_configuration(self, client):
        body = client.get(
            "/runtime", headers={"Authorization": "Bearer s3cret"}
        ).json()["configuration"]
        assert body["default_model"] == "sonnet"
        assert body["provider"] == "anthropic"

    def test_patch_writes_the_provider_the_console_chose(self, client, runtime_file):
        """The route, not just the writer underneath it.

        The console picks a provider and a model together, and a route that
        accepted the provider and dropped it would leave a mind pointed at an
        upstream that does not host its model — with the reply still saying
        saved.
        """
        response = client.patch(
            "/runtime",
            json={"default_model": "qwen35-131k", "provider": "ollama"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        loaded = runtime_api.load_runtime(runtime_file)
        assert (loaded["provider"], loaded["default_model"]) == ("ollama", "qwen35-131k")

    def test_patch_writes_the_model_to_disk(self, client, runtime_file):
        response = client.patch(
            "/runtime",
            json={"default_model": "opus"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        assert response.json()["configuration"]["default_model"] == "opus"
        assert "default_model: opus" in runtime_file.read_text()

    def test_patch_rejects_a_missing_token(self, client, runtime_file):
        assert client.patch("/runtime", json={"default_model": "opus"}).status_code == 401
        assert "default_model: sonnet" in runtime_file.read_text()

    def test_patch_refuses_when_no_token_is_configured(
        self, client, runtime_file, monkeypatch
    ):
        monkeypatch.delenv("MIND_KEY", raising=False)
        monkeypatch.delenv("COMMS_BEARER_TOKEN", raising=False)
        assert client.patch("/runtime", json={"default_model": "opus"}).status_code == 503

    def test_patch_rejects_a_bad_model_name(self, client, runtime_file):
        response = client.patch(
            "/runtime",
            json={"default_model": "opus; rm -rf /"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 400
        assert "default_model: sonnet" in runtime_file.read_text()


@pytest.mark.parametrize("first_action", ["model", "settings"])
def test_overlapping_runtime_routes_preserve_both_successful_updates_across_processes(
    runtime_file, monkeypatch, first_action, tmp_path,
):
    """Separate route workers preserve distinct writes under a stale replacement schedule."""
    monkeypatch.setenv("MIND_KEY", "separate-process-token")
    proxy = _ProcessProxy()
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    proxy_thread.start()
    context = multiprocessing.get_context("spawn")
    phases = context.Queue()
    outcomes = context.Queue()
    first_release = context.Event()
    second_release = context.Event()
    second_action = "settings" if first_action == "model" else "model"
    proxy_url = f"http://127.0.0.1:{proxy.server_port}"
    source_root = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("INFERENCE_PROXY_URL", proxy_url)
    monkeypatch.setenv("MIND_PROXY_KEY", "separate-process-proxy-key")
    # Story 1172: the recorded-list channel — the hive's list written beside
    # the key, naming the local proxy the workers dial. The workers inherit
    # the folder, and the key file holds the key the workers carry, so their
    # model-window check passes as it does on a hive that wrote the list.
    key_folder = tmp_path / "mind-key"
    key_folder.mkdir(parents=True, exist_ok=True)
    (key_folder / "key").write_text("separate-process-token")
    (key_folder / mind_key.RECORDED_INFERENCE_FILE).write_text(
        json.dumps({"addresses": [proxy_url]}))
    monkeypatch.setenv("MIND_KEY_FILE", str(key_folder / "key"))
    first = context.Process(
        target=_overlapping_route_writer,
        args=(str(runtime_file), proxy_url, str(source_root), "first", first_action, first_release,
              second_release, phases, outcomes),
    )
    second = context.Process(
        target=_overlapping_route_writer,
        args=(str(runtime_file), proxy_url, str(source_root), "second", second_action, first_release,
              second_release, phases, outcomes),
    )
    main_module, previous_main_file, previous_path = _prepare_spawn_from_current_test_source()
    try:
        first.start()
        _await_phase(phases, ("replace", "first"))
        second.start()

        # With flock the second worker reports its real attempt then blocks.
        # Without it, it reaches its own prepared replacement. Both are useful
        # schedule observations; the durable fresh read below is the oracle.
        second_boundary = _await_one_of(
            phases, {("flock", "second"), ("replace", "second")}
        )
        first_release.set()
        if second_boundary == ("flock", "second"):
            _await_phase(phases, ("replace", "second"))
        second_release.set()
        first.join(20)
        second.join(20)
        app = FastAPI()
        runtime_api.install_runtime_routes(
            app, path=runtime_file, mind_id="mind-1", log=logging.getLogger("test")
        )
        with TestClient(app, raise_server_exceptions=False) as client:
            fresh_configuration = client.get(
                "/runtime", headers={"Authorization": "Bearer separate-process-token"}
            )
            fresh_settings = client.get(
                "/runtime/settings", headers={"Authorization": "Bearer separate-process-token"}
            )
    finally:
        first_release.set()
        second_release.set()
        if first.is_alive():
            first.join(2)
        if second.is_alive():
            second.join(2)
        proxy.shutdown()
        proxy_thread.join()
        proxy.server_close()
        _restore_spawn_source(main_module, previous_main_file, previous_path)

    assert first.exitcode == 0
    assert second.exitcode == 0
    result = [outcomes.get(timeout=5) for _ in range(2)]
    assert {(position, action, status) for position, action, status, _ in result} == {
        ("first", first_action, 200),
        ("second", second_action, 200),
    }

    durable = yaml.safe_load(runtime_file.read_text())
    assert durable["default_model"] == "model-b"
    assert durable["provider"] == "proxy"
    assert durable["model_context_window"] == 200_000
    assert durable["rotation_threshold_percent"] == 40
    assert durable["resume_policy"] == "always"

    assert fresh_configuration.status_code == 200
    assert fresh_settings.status_code == 200
    assert fresh_configuration.json()["configuration"]["default_model"] == "model-b"
    assert fresh_settings.json()["rotation_threshold_tokens"] == 80_000


class _Response:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class TestRegisterWithBroker:
    async def test_posts_runtime_yaml_to_the_broker(self, runtime_file, monkeypatch):
        monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
        monkeypatch.setenv("MIND_KEY", "admin")
        posted: dict = {}

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, json, headers, timeout, **kwargs):
                posted.update(url=url, payload=json, headers=headers)
                return _Response()

        import logging

        with patch("aiohttp.ClientSession", _Session):
            await runtime_api.register_with_broker(
                runtime_file, mind_name="example", mind_id="mind-1",
                log=logging.getLogger("test"),
            )

        assert posted["url"] == "http://hive-comms:8424/broker/minds"
        assert posted["headers"]["Authorization"] == "Bearer admin"
        assert posted["payload"]["model"] == "sonnet"
        assert posted["payload"]["gateway_url"] == "http://example:8420"

    async def test_registers_an_edited_model_after_a_restart(
        self, runtime_file, monkeypatch
    ):
        monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
        monkeypatch.setenv("MIND_KEY", "admin")
        runtime_api.update_runtime_fields(runtime_file, {"default_model": "opus"})
        posted: dict = {}

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, json, headers, timeout, **kwargs):
                posted.update(payload=json)
                return _Response()

        import logging

        with patch("aiohttp.ClientSession", _Session):
            await runtime_api.register_with_broker(
                runtime_file, mind_name="example", mind_id="mind-1",
                log=logging.getLogger("test"),
            )

        assert posted["payload"]["model"] == "opus"

    async def test_unreachable_broker_does_not_stop_the_mind(
        self, runtime_file, monkeypatch
    ):
        monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
        monkeypatch.setenv("MIND_KEY", "admin")

        class _Session:
            async def __aenter__(self):
                raise OSError("connection refused")

            async def __aexit__(self, *exc):
                return False

        import logging

        with patch("aiohttp.ClientSession", _Session):
            await runtime_api.register_with_broker(
                runtime_file, mind_name="example", mind_id="mind-1",
                log=logging.getLogger("test"),
            )  # no raise

    async def test_no_comms_configured_is_a_no_op(self, runtime_file, monkeypatch):
        monkeypatch.delenv("COMMS_URL", raising=False)
        monkeypatch.setenv("MIND_KEY", "admin")
        import logging

        with patch(
            "aiohttp.ClientSession", side_effect=AssertionError("should not connect")
        ):
            await runtime_api.register_with_broker(
                runtime_file, mind_name="example", mind_id="mind-1",
                log=logging.getLogger("test"),
            )


class _StatusResponse:
    def __init__(self, status):
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _session_returning(statuses):
    """An aiohttp.ClientSession stand-in that answers from a status script.

    A status of None raises OSError instead — an unreachable broker.
    """
    script = list(statuses)

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def post(self, url, json, headers, timeout, **kwargs):
            status = script.pop(0) if script else script_default
            if status is None:
                raise OSError("connection refused")
            return _StatusResponse(status)

    script_default = script[-1] if script else 200
    return _Session


class TestRegistrationLoop:
    """One test per shipped requirement; the loop is the boot-race fix."""

    @pytest.fixture(autouse=True)
    def _comms_env(self, monkeypatch):
        monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
        monkeypatch.setenv("MIND_KEY", "admin")

    async def test_registers_once_the_broker_comes_up_without_a_restart(
        self, runtime_file
    ):
        """Req 1: boot wires the loop in; attempts fail while comms is down
        and succeed the moment it returns — waiting retry delays, not a
        restart, in between."""
        import asyncio
        import logging
        from unittest.mock import AsyncMock

        # The race fix is dead code unless startup actually schedules the
        # loop — deleting the ensure_future line must fail this test.
        from minds import mind_server

        scheduled = AsyncMock()
        with patch.object(runtime_api, "registration_loop", scheduled), \
                patch.object(mind_server.skills_api, "check_at_start", AsyncMock()), \
                patch.object(next(iter(mind_server.ADAPTERS.values())),
                             "_fetch_secrets_on_startup", AsyncMock()):
            with TestClient(mind_server.app):
                pass
        assert scheduled.called, f"{mind_server.NAME} never starts the loop"

        outcomes: list[str] = []
        sleeps: list[float] = []
        real = runtime_api.register_with_broker

        async def recording_register(*args, **kw):
            outcome = await real(*args, **kw)
            outcomes.append(outcome)
            return outcome

        async def recording_sleep(seconds):
            sleeps.append(seconds)
            if "registered" in outcomes:
                raise asyncio.CancelledError

        with patch(
            "aiohttp.ClientSession", _session_returning([None, None, 200])
        ), patch.object(runtime_api, "register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await runtime_api.registration_loop(
                    runtime_file, mind_name="example", mind_id="mind-1",
                    log=logging.getLogger("test"), sleep=recording_sleep,
                )

        assert outcomes == ["retry", "retry", "registered"]
        # Retry waits between the failures, heartbeat wait after the success
        # — a loop that ignores outcomes sleeps the wrong sequence.
        assert sleeps == [1.0, 2.0, 300.0]

    async def test_retry_delays_grow_and_never_exceed_sixty_seconds(
        self, runtime_file
    ):
        """Req 2: backoff doubles per failure and caps at 60s."""
        import asyncio
        import logging

        sleeps: list[float] = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 9:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([None])):
            with pytest.raises(asyncio.CancelledError):
                await runtime_api.registration_loop(
                    runtime_file, mind_name="example", mind_id="mind-1",
                    log=logging.getLogger("test"), sleep=fake_sleep,
                )

        assert sleeps == [1.0, 2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]

    async def test_a_rejected_registration_keeps_retrying_slowly(
        self, runtime_file, caplog
    ):
        """This registration is the only channel by which the gateway learns
        the credential this mind now demands back, so a loop that gave up on a
        4xx would leave the mind refusing every gateway call until somebody
        restarted it. It retries at the heartbeat cadence — slow, and loud
        every time — which is also the only thing that heals a comms bearer
        rotated while the mind was up."""
        import asyncio
        import logging

        caplog.set_level(logging.ERROR, logger="test-rejected")
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) >= 3:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([401])):
            with pytest.raises(asyncio.CancelledError):
                await runtime_api.registration_loop(
                    runtime_file, mind_name="example", mind_id="mind-1",
                    log=logging.getLogger("test-rejected"), sleep=fake_sleep,
                    refused_fast_tries=0,
                )

        assert sleeps == [300.0, 300.0, 300.0], "a rejection that does not clear settles to the slow cadence"
        rejected = [r for r in caplog.records if "mind.register.rejected" in r.message]
        assert len(rejected) == 3

    async def test_a_broker_server_error_is_retried(self, runtime_file):
        """Req 4: a 5xx is the broker's problem, not the payload's."""
        import asyncio
        import logging

        outcomes: list[str] = []
        real = runtime_api.register_with_broker

        async def recording_register(*args, **kw):
            outcome = await real(*args, **kw)
            outcomes.append(outcome)
            return outcome

        sleeps: list[float] = []

        async def recording_sleep(seconds):
            sleeps.append(seconds)
            if "registered" in outcomes:
                raise asyncio.CancelledError

        with patch(
            "aiohttp.ClientSession", _session_returning([503, 200])
        ), patch.object(runtime_api, "register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await runtime_api.registration_loop(
                    runtime_file, mind_name="example", mind_id="mind-1",
                    log=logging.getLogger("test"), sleep=recording_sleep,
                )

        assert outcomes == ["retry", "registered"]
        assert sleeps == [1.0, 300.0]

    async def test_the_heartbeat_reregisters_after_five_minutes(self, runtime_file):
        """Req 5: success is followed by another registration a heartbeat later."""
        import asyncio
        import logging

        registrations = 0
        sleeps: list[float] = []
        real = runtime_api.register_with_broker

        async def recording_register(*args, **kw):
            nonlocal registrations
            outcome = await real(*args, **kw)
            if outcome == "registered":
                registrations += 1
            return outcome

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if registrations >= 2:
                raise asyncio.CancelledError

        with patch(
            "aiohttp.ClientSession", _session_returning([200])
        ), patch.object(runtime_api, "register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await runtime_api.registration_loop(
                    runtime_file, mind_name="example", mind_id="mind-1",
                    log=logging.getLogger("test"), sleep=fake_sleep,
                )

        assert registrations == 2
        assert sleeps[0] == 300.0


class TestVoice:
    """A mind's voice is a field on the mind, written like its model."""

    def test_creates_the_field_on_a_mind_scaffolded_before_voices(self, runtime_file):
        """Every installed mind predates the field; refusing would make it
        unsettable on all of them."""
        assert "voice" not in runtime_file.read_text()
        loaded = runtime_api.update_runtime_fields(runtime_file, {"voice": "bm_george"})
        assert loaded["voice"] == "bm_george"
        assert "voice: bm_george" in runtime_file.read_text()

    def test_a_second_write_replaces_rather_than_appends(self, runtime_file):
        runtime_api.update_runtime_fields(runtime_file, {"voice": "bm_george"})
        runtime_api.update_runtime_fields(runtime_file, {"voice": "am_michael"})
        text = runtime_file.read_text()
        assert text.count("voice:") == 1
        assert "voice: am_michael" in text

    def test_a_missing_model_line_is_still_refused(self, runtime_file):
        """An absent voice means an old mind; an absent model means a broken
        file, and the two must not share a remedy."""
        runtime_file.write_text(RUNTIME.replace("default_model: sonnet", ""))
        with pytest.raises(ValueError):
            runtime_api.update_runtime_fields(runtime_file, {"default_model": "opus"})

    def test_registration_carries_the_voice_for_the_voice_server(self, runtime_file):
        """The broker row is the cache the voice server reads."""
        runtime_api.update_runtime_fields(runtime_file, {"voice": "bm_george"})
        assert runtime_api.registration_payload(runtime_file)["voice"] == "bm_george"

    def test_registration_omits_an_unset_voice_rather_than_clearing_it(
        self, runtime_file
    ):
        assert "voice" not in runtime_api.registration_payload(runtime_file)


class TestVoiceEngine:
    """Which engine speaks a mind is a field on the mind, like its voice."""

    def test_writes_the_engine_and_the_voice_in_one_write(self, runtime_file):
        loaded = runtime_api.update_runtime_fields(
            runtime_file, {"voice_engine": "kokoro", "voice": "af_heart"}
        )
        assert (loaded["voice_engine"], loaded["voice"]) == ("kokoro", "af_heart")
        assert runtime_api.load_runtime(runtime_file)["voice_engine"] == "kokoro"

    def test_an_unknown_engine_is_refused_and_nothing_is_written(self, runtime_file):
        before = runtime_file.read_text()
        with pytest.raises(ValueError) as exc:
            runtime_api.update_runtime_fields(runtime_file, {"voice_engine": "festival"})
        assert "festival" in str(exc.value)
        assert runtime_file.read_text() == before

    def test_an_underscored_clip_filename_is_accepted(self, runtime_file):
        """Real reference clips are named `_something_voice_ref.wav`."""
        runtime_api.update_runtime_fields(
            runtime_file,
            {"voice_engine": "chatterbox", "voice": "_dramitac_mono_voice_ref.wav"},
        )
        assert (
            runtime_api.load_runtime(runtime_file)["voice"]
            == "_dramitac_mono_voice_ref.wav"
        )

    def test_a_clip_name_holding_a_separator_is_refused(self, runtime_file):
        before = runtime_file.read_text()
        with pytest.raises(ValueError):
            runtime_api.update_runtime_fields(runtime_file, {"voice": "../../etc/passwd"})
        assert runtime_file.read_text() == before

    def test_a_good_engine_with_a_bad_voice_writes_neither(self, runtime_file):
        before = runtime_file.read_text()
        with pytest.raises(ValueError):
            runtime_api.update_runtime_fields(
                runtime_file, {"voice_engine": "kokoro", "voice": "not a voice"}
            )
        assert runtime_file.read_text() == before

    def test_registration_carries_the_engine(self, runtime_file):
        runtime_api.update_runtime_fields(runtime_file, {"voice_engine": "kokoro"})
        payload = runtime_api.registration_payload(runtime_file)
        assert payload["voice_engine"] == "kokoro"

    def test_registration_omits_an_unset_engine_rather_than_clearing_it(
        self, runtime_file
    ):
        assert "voice_engine" not in runtime_api.registration_payload(runtime_file)


class TestVoiceRoute:
    def test_patch_writes_a_voice_without_restating_the_model(
        self, client, runtime_file
    ):
        """The picker sets one field; forcing it to resend the model invites
        writing a stale one back over a fresh edit."""
        response = client.patch(
            "/runtime",
            json={"voice": "bm_george"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        assert response.json()["configuration"]["voice"] == "bm_george"
        assert runtime_api.load_runtime(runtime_file)["default_model"] == "sonnet"

    def test_patch_writes_a_model_and_a_voice_in_one_write(self, client, runtime_file):
        response = client.patch(
            "/runtime",
            json={"default_model": "opus", "voice": "am_michael"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 200
        loaded = runtime_api.load_runtime(runtime_file)
        assert (loaded["default_model"], loaded["voice"]) == ("opus", "am_michael")

    def test_patch_writes_the_engine_and_the_voice_in_one_request(
        self, client, runtime_file
    ):
        """The route, not just the writer underneath it.

        `TestVoiceEngine` drives `update_runtime_fields` directly, so dropping
        `voice_engine` from `CONSOLE_FIELDS` left the whole suite green while
        the route refused every engine the console sent.
        """
        response = client.patch(
            "/runtime",
            json={"voice_engine": "kokoro", "voice": "af_heart"},
            headers={"Authorization": "Bearer s3cret"},
        )

        assert response.status_code == 200
        loaded = runtime_api.load_runtime(runtime_file)
        assert (loaded["voice_engine"], loaded["voice"]) == ("kokoro", "af_heart")

    def test_the_runtime_report_names_the_engine(self, client, runtime_file):
        """The console's picker reads this to show which engine is selected,
        so dropping it from `PUBLIC_FIELDS` is a panel that cannot render."""
        runtime_api.update_runtime_fields(runtime_file, {"voice_engine": "kokoro"})

        body = client.get(
            "/runtime", headers={"Authorization": "Bearer s3cret"}
        ).json()["configuration"]

        assert body["voice_engine"] == "kokoro"

    def test_patch_refuses_a_provider_with_no_model(self, client, runtime_file):
        """The two travel together even though each field is optional."""
        response = client.patch(
            "/runtime",
            json={"provider": "ollama"},
            headers={"Authorization": "Bearer s3cret"},
        )

        assert response.status_code == 400
        assert runtime_api.load_runtime(runtime_file)["provider"] == "anthropic"

    def test_patch_refuses_an_engine_that_does_not_exist(self, client, runtime_file):
        before = runtime_file.read_text()
        response = client.patch(
            "/runtime",
            json={"voice_engine": "festival"},
            headers={"Authorization": "Bearer s3cret"},
        )

        assert response.status_code == 400
        assert runtime_file.read_text() == before

    def test_patch_with_nothing_writable_is_refused(self, client, runtime_file):
        response = client.patch(
            "/runtime",
            json={"nonsense": "x"},
            headers={"Authorization": "Bearer s3cret"},
        )
        assert response.status_code == 400
        assert "voice" not in runtime_file.read_text()

    def test_get_reports_the_voice_the_page_renders(self, client, runtime_file):
        client.patch(
            "/runtime",
            json={"voice": "bm_george"},
            headers={"Authorization": "Bearer s3cret"},
        )
        body = client.get(
            "/runtime", headers={"Authorization": "Bearer s3cret"}
        ).json()["configuration"]
        assert body["voice"] == "bm_george"


class TestTheConfigurationReadIsGuarded:
    """It served open under a comment in the guard above claiming otherwise,
    so every field the allowlist admits was readable from the LAN — and the
    next field anybody adds to it would have been too."""

    def test_an_unauthenticated_read_is_refused(self, client):
        assert client.get("/runtime").status_code == 401

    def test_the_admin_credential_reads_it(self, client):
        response = client.get(
            "/runtime", headers={"Authorization": "Bearer s3cret"}
        )
        assert response.status_code == 200
        assert "configuration" in response.json()


class TestARefusedRegistrationAfterARename:
    @pytest.fixture(autouse=True)
    def _comms_env(self, monkeypatch):
        # Without the gateway's address and a mind key the loop skips registering, so
        # the test must set both itself and not lean on the machine it runs on.
        monkeypatch.setenv("COMMS_URL", "http://hive-comms:8424")
        monkeypatch.setenv("MIND_KEY", "admin")

    @pytest.mark.asyncio
    async def test_a_registration_the_gateway_refuses_at_first_is_retried_in_seconds_and_then_registers(
        self, runtime_file
    ):
        """A mind renamed just now boots while the gateway still holds its old
        name and refuses it. It must register on its own within seconds, not
        after a five minute heartbeat."""
        import asyncio
        import logging

        sleeps: list[float] = []
        outcomes: list[str] = []
        real = runtime_api.register_with_broker

        async def recording_register(*args, **kw):
            outcome = await real(*args, **kw)
            outcomes.append(outcome)
            return outcome

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            if "registered" in outcomes:
                raise asyncio.CancelledError

        with patch("aiohttp.ClientSession", _session_returning([403, 403, 200])), \
                patch.object(runtime_api, "register_with_broker", recording_register):
            with pytest.raises(asyncio.CancelledError):
                await runtime_api.registration_loop(
                    runtime_file, mind_name="example", mind_id="mind-1",
                    log=logging.getLogger("test"), sleep=fake_sleep,
                )

        assert outcomes == ["rejected", "rejected", "registered"]
        assert sleeps[:2] == [1.0, 2.0] and max(sleeps[:2]) < 300.0
