"""Creation failures never publish a session or displace a surface binding.

All persistence and transport are isolated doubles; no live database or mind.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

from comms import bootstrap_loader, sessions


@pytest.fixture
def creation(monkeypatch):
    rows = {"previous": {"id": "previous", "status": "running"}}
    bindings = {("telegram", "123"): "previous"}
    mgr = sessions.SessionManager()

    async def atomically(write):
        await write(None)

    async def insert(**fields):
        fields.pop("unit", None)
        rows[fields["id"]] = fields

    async def update(sid, **fields):
        fields.pop("unit", None)
        rows[sid].update(fields)

    async def delete(sid):
        rows.pop(sid, None)

    async def bind(**fields):
        bindings[(fields["client_type"], fields["client_ref"])] = fields["session_id"]

    async def update_if(sid, expected, **fields):
        if sid not in rows or any(rows[sid].get(k) != v for k, v in expected.items()):
            return {"rows": 0}
        await update(sid, **fields)
        return {"rows": 1}

    async def bound(surface, ref, **kwargs):
        sid = bindings.get((surface, ref))
        return {"session_id": sid} if sid else None

    async def publish(unit, surface, ref, sid, prior):
        if bindings.get((surface, ref)) != prior:
            return {"rows": 0}
        bindings[(surface, ref)] = sid
        return {"rows": 1}

    monkeypatch.setattr(sessions, "_atomically", atomically)
    monkeypatch.setattr(sessions.core, "create_session", insert)
    monkeypatch.setattr(sessions.core, "update_session", update)
    monkeypatch.setattr(sessions.core, "delete_session", delete)
    monkeypatch.setattr(sessions.core, "bind_surface", bind)
    monkeypatch.setattr(sessions.core, "bound_session", bound)
    monkeypatch.setattr(sessions.core, "update_session_if", update_if)
    monkeypatch.setattr(sessions, "_bind_created_if_unchanged", publish)
    monkeypatch.setattr(mgr, "_get_row", AsyncMock(side_effect=lambda sid: rows.get(sid)))
    monkeypatch.setattr(sessions.core, "get_mind", AsyncMock(return_value={
        "mind_id": "test", "name": "test", "model": "model", "harness": ""}))
    monkeypatch.setattr(mgr, "_refuse_unavailable_harness", AsyncMock())
    monkeypatch.setattr(mgr, "_remember_mind_name", lambda *args: None)
    monkeypatch.setattr(mgr, "_names_file_failures", lambda: [])
    monkeypatch.setattr(mgr, "_session_dict", AsyncMock(side_effect=lambda sid: rows[sid]))
    monkeypatch.setattr(bootstrap_loader, "compose_prompt_blocks", AsyncMock(return_value="soul"))
    monkeypatch.setattr(mgr, "_spawn", AsyncMock())
    # The mind, asked to end a session whose start was not confirmed. It does
    # not answer unless a test says it does.
    ended = AsyncMock(return_value=False)
    monkeypatch.setattr(mgr, "_ended_on_mind", ended)
    monkeypatch.setattr(sessions.sessions_ops, "find_sessions",
                        AsyncMock(side_effect=lambda **asked: [
                            row for row in rows.values() if row.get("status") == asked.get("status")]))

    async def create():
        return await mgr.create_session("telegram", "123", "123", mind_id="test")

    return SimpleNamespace(mgr=mgr, rows=rows, bindings=bindings, create=create, ended=ended)


@pytest.mark.parametrize("failure", [ValueError("bad bootstrap"), asyncio.CancelledError()])
def test_bootstrap_failure_writes_nothing(creation, monkeypatch, failure):
    monkeypatch.setattr(bootstrap_loader, "compose_prompt_blocks", AsyncMock(side_effect=failure))
    with pytest.raises(type(failure)):
        asyncio.run(creation.create())
    assert list(creation.rows) == ["previous"]
    assert creation.bindings[("telegram", "123")] == "previous"
    creation.mgr._spawn.assert_not_awaited()


@pytest.mark.parametrize("failure", [
    aiohttp.ClientConnectorError(SimpleNamespace(host="invalid", port=1, ssl=False), OSError("DNS")),
    sessions.MindSpawnFailed("refused", kind="refused"),
    sessions.MindSpawnFailed("credential refused", kind="credential"),
    # Raised before anything was sent.
    sessions.MindCallFailed("no credential could be read"),
])
def test_known_spawn_failure_deletes_only_new_row(creation, failure):
    creation.mgr._spawn.side_effect = failure
    with pytest.raises(sessions.MindCallFailed):
        asyncio.run(creation.create())
    assert list(creation.rows) == ["previous"]
    assert creation.bindings[("telegram", "123")] == "previous"
    assert creation.mgr._spawn.await_count == 1


@pytest.mark.parametrize("failure", [aiohttp.ServerDisconnectedError(), asyncio.TimeoutError(),
                                      asyncio.CancelledError()])
def test_a_start_the_mind_cannot_be_asked_about_keeps_its_row_unbound_and_marked_unconfirmed(creation, failure):
    creation.mgr._spawn.side_effect = failure
    expected = sessions.MindCallFailed if isinstance(failure, (aiohttp.ClientError, TimeoutError)) else type(failure)
    with pytest.raises(expected):
        asyncio.run(creation.create())
    fresh = [row for sid, row in creation.rows.items() if sid != "previous"]
    assert len(fresh) == 1
    # Never left `starting`: that is a creation still being made.
    assert fresh[0]["status"] == "creation_unknown"
    # And the mind is not told to end it: it may still be starting it, and
    # ending a session it has not registered yet ends nothing.
    assert creation.ended.await_count == 0
    assert creation.bindings[("telegram", "123")] == "previous"
    assert creation.mgr._spawn.await_count == 1


def test_a_start_the_mind_said_failed_leaves_no_row_once_the_mind_has_ended_it(creation):
    """The mind answered that starting failed: whatever it left half up is
    ended, and nothing is left behind for anyone to be unable to remove."""
    creation.mgr._spawn.side_effect = sessions.MindSpawnFailed(
        "spawn failed", kind="failed", said="the harness exited at once")
    creation.ended.return_value = True
    with pytest.raises(sessions.MindSpawnNotStarted) as caught:
        asyncio.run(creation.create())
    assert caught.value.said == "the harness exited at once"
    assert list(creation.rows) == ["previous"]
    assert creation.bindings[("telegram", "123")] == "previous"
    assert creation.ended.await_count == 1


def test_a_start_the_mind_said_failed_keeps_its_row_when_the_mind_cannot_be_told_to_end_it(creation):
    creation.mgr._spawn.side_effect = sessions.MindSpawnFailed("spawn failed", kind="failed")
    with pytest.raises(sessions.MindCreationPending):
        asyncio.run(creation.create())
    fresh = [row for sid, row in creation.rows.items() if sid != "previous"]
    assert [row["status"] for row in fresh] == ["creation_unknown"]


def test_a_failure_that_is_not_the_minds_keeps_its_own_meaning_and_leaves_no_row(creation):
    creation.mgr._spawn.side_effect = RuntimeError("programming bug")
    with pytest.raises(RuntimeError, match="programming bug"):
        asyncio.run(creation.create())
    assert list(creation.rows) == ["previous"]


def test_success_publishes_only_after_spawn(creation):
    async def spawn(sid, *_args, **_kwargs):
        assert creation.rows[sid]["status"] == "starting"
        assert creation.bindings[("telegram", "123")] == "previous"
    creation.mgr._spawn.side_effect = spawn
    result = asyncio.run(creation.create())
    assert result["status"] == "running"
    assert creation.bindings[("telegram", "123")] == result["id"]
    assert creation.rows["previous"]["status"] == "running"


def test_cleanup_error_is_logged_without_replacing_spawn_failure(creation, monkeypatch, caplog):
    failure = sessions.MindSpawnFailed("explicit refusal", kind="refused")
    creation.mgr._spawn.side_effect = failure
    monkeypatch.setattr(sessions.core, "delete_session", AsyncMock(side_effect=RuntimeError("cleanup broke")))
    with pytest.raises(sessions.MindSpawnNotStarted) as caught:
        asyncio.run(creation.create())
    assert caught.value.__cause__ is failure
    assert "Failed creation cleanup" in caplog.text
    assert creation.bindings[("telegram", "123")] == "previous"
    assert all(row["status"] == "starting" for sid, row in creation.rows.items() if sid != "previous")


def test_cleanup_cancellation_keeps_nonrunning_unbound_invariant(creation, monkeypatch):
    creation.mgr._spawn.side_effect = sessions.MindSpawnNotStarted("explicit refusal")
    monkeypatch.setattr(sessions.core, "delete_session", AsyncMock(side_effect=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(creation.create())
    assert creation.bindings[("telegram", "123")] == "previous"
    assert all(row["status"] == "starting" for sid, row in creation.rows.items() if sid != "previous")


def test_failed_creation_does_not_undo_concurrent_rebind(creation):
    async def spawn(*_args, **_kwargs):
        creation.rows["concurrent"] = {"id": "concurrent", "status": "running"}
        creation.bindings[("telegram", "123")] = "concurrent"
        raise sessions.MindSpawnNotStarted("refused")
    creation.mgr._spawn.side_effect = spawn
    with pytest.raises(sessions.MindCallFailed):
        asyncio.run(creation.create())
    assert set(creation.rows) == {"previous", "concurrent"}
    assert creation.bindings[("telegram", "123")] == "concurrent"


@pytest.mark.parametrize("status, expected", [(401, "credential"), (409, "refused"), (500, "failed")])
def test_real_spawn_maps_explicit_refusal(monkeypatch, status, expected):
    from comms import mind_maintenance
    monkeypatch.setattr(mind_maintenance, "check", AsyncMock())
    mgr = sessions.SessionManager()
    monkeypatch.setattr(mgr, "_get_mind_row", AsyncMock(return_value={"gateway_url": "http://invalid", "name": "test"}))
    monkeypatch.setattr(mgr, "_get_row", AsyncMock(return_value={"harness": ""}))
    monkeypatch.setattr(mgr, "conversation_harness", AsyncMock(return_value=""))
    monkeypatch.setattr(mgr, "get_carry_forward", AsyncMock(return_value=""))
    monkeypatch.setattr(mgr, "mind_auth_headers", AsyncMock(return_value={}))

    class Response:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def read(self): return b"refused"
        async def text(self): return "refused"

    response = Response()
    response.status = status

    class HTTP:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def post(self, *args, **kwargs): return response

    monkeypatch.setattr(aiohttp, "ClientSession", HTTP)
    with pytest.raises(sessions.MindSpawnFailed) as caught:
        asyncio.run(mgr._spawn("new", "model", resume_sid="conversation", mind_id="test"))
    assert caught.value.kind == expected
    # Not a MindCallFailed: a turn, a rotation or a switch that respawns a
    # conversation catches those and carries on, and must not swallow this.
    assert not isinstance(caught.value, sessions.MindCallFailed)
    assert "new" not in mgr._procs


@pytest.fixture
def create_endpoint():
    # Execute the actual endpoint body, without importing server startup and
    # its unrelated live-service dependencies. This tests API mapping rather
    # than duplicating the handler's exception logic in a test helper.
    import ast
    from pathlib import Path
    from starlette.responses import JSONResponse

    source = Path(sessions.__file__).with_name("server.py").read_text()
    endpoint = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "create_session")
    endpoint.decorator_list = []
    for argument in endpoint.args.args:
        argument.annotation = None
    namespace = {
        "sessions": sessions, "JSONResponse": JSONResponse,
        "_caller": lambda request: "test",
        # `holder_keys` None is "any caller": these tests map spawn failures,
        # so the surface-binding check a mind's key gets (review 887, J3) is
        # not the one under test and is held open here.
        "user_access": SimpleNamespace(
            owns_mind=AsyncMock(return_value=True),
            holder_keys=AsyncMock(return_value=None),
            mind_is_named_in=lambda keys, mind: True),
        "_caller_reaches_mind": AsyncMock(return_value=True),
        "surface_claims": SimpleNamespace(sender_reaches=AsyncMock(return_value=True)),
    }
    exec(compile(ast.Module(body=[endpoint], type_ignores=[]), "server.py", "exec"), namespace)
    return namespace


@pytest.mark.parametrize("failure", [sessions.MindSpawnNotStarted("DNS connection failed"),
                                      sessions.MindSpawnNotStarted("HTTP 409 refusal"),
                                      sessions.MindCallFailed("spawn outcome unknown")])
def test_create_api_maps_typed_failure_to_meaningful_503(create_endpoint, failure):
    import json
    create_endpoint["session_mgr"] = SimpleNamespace(create_session=AsyncMock(side_effect=failure))
    body = SimpleNamespace(surface="telegram", surface_id="123", client_ref="123",
                           model="model", surface_prompt=None, allowed_directories=None,
                           mind_id="test", name=None, color=None)
    response = asyncio.run(create_endpoint["create_session"](body, object()))
    assert response.status_code == 503
    payload = json.loads(response.body)
    assert payload["mind_id"] == "test"
    assert payload["error"] == getattr(failure, "reason", "mind_call_failed")
    assert str(failure) not in payload["detail"]


def test_dns_failure_reaches_api_as_503_and_leaves_no_ghost(creation, create_endpoint):
    creation.mgr._spawn.side_effect = aiohttp.ClientConnectorError(
        SimpleNamespace(host="invalid", port=1, ssl=False), OSError("DNS"))
    create_endpoint["session_mgr"] = creation.mgr
    body = SimpleNamespace(surface="telegram", surface_id="123", client_ref="123",
                           model="model", surface_prompt=None, allowed_directories=None,
                           mind_id="test", name=None, color=None)
    response = asyncio.run(create_endpoint["create_session"](body, object()))
    assert response.status_code == 503
    assert b"could not be reached" in response.body
    assert set(creation.rows) == {"previous"}
    assert creation.bindings[("telegram", "123")] == "previous"


@pytest.mark.parametrize("failure", [ValueError("validation"), RuntimeError("programming bug"),
                                      asyncio.CancelledError()])
def test_create_api_does_not_mask_other_errors(create_endpoint, failure):
    create_endpoint["session_mgr"] = SimpleNamespace(create_session=AsyncMock(side_effect=failure))
    body = SimpleNamespace(surface="telegram", surface_id="123", client_ref="123",
                           model="model", surface_prompt=None, allowed_directories=None,
                           mind_id="test", name=None, color=None)
    with pytest.raises(type(failure)):
        asyncio.run(create_endpoint["create_session"](body, object()))
