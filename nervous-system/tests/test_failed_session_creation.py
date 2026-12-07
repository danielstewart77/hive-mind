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

    monkeypatch.setattr(sessions, "_atomically", atomically)
    monkeypatch.setattr(sessions.core, "create_session", insert)
    monkeypatch.setattr(sessions.core, "update_session", update)
    monkeypatch.setattr(sessions.core, "delete_session", delete)
    monkeypatch.setattr(sessions.core, "bind_surface", bind)
    monkeypatch.setattr(sessions.core, "get_mind", AsyncMock(return_value={
        "mind_id": "test", "name": "test", "model": "model", "harness": ""}))
    monkeypatch.setattr(mgr, "_refuse_unavailable_harness", AsyncMock())
    monkeypatch.setattr(mgr, "_remember_mind_name", lambda *args: None)
    monkeypatch.setattr(mgr, "_names_file_failures", lambda: [])
    monkeypatch.setattr(mgr, "_session_dict", AsyncMock(side_effect=lambda sid: rows[sid]))
    monkeypatch.setattr(bootstrap_loader, "compose_prompt_blocks", AsyncMock(return_value="soul"))
    monkeypatch.setattr(mgr, "_spawn", AsyncMock())

    async def create():
        return await mgr.create_session("telegram", "123", "123", mind_id="test")

    return SimpleNamespace(mgr=mgr, rows=rows, bindings=bindings, create=create)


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
    sessions.MindSpawnNotStarted("refused"),
    sessions.MindRefusedCredential("credential refused"),
])
def test_known_spawn_failure_deletes_only_new_row(creation, failure):
    creation.mgr._spawn.side_effect = failure
    with pytest.raises(sessions.MindCallFailed):
        asyncio.run(creation.create())
    assert list(creation.rows) == ["previous"]
    assert creation.bindings[("telegram", "123")] == "previous"
    assert creation.mgr._spawn.await_count == 1


@pytest.mark.parametrize("failure", [aiohttp.ServerDisconnectedError(), asyncio.TimeoutError(),
                                      asyncio.CancelledError(), RuntimeError("programming bug")])
def test_unknown_outcome_keeps_closed_unbound_identity_without_retry(creation, failure):
    creation.mgr._spawn.side_effect = failure
    expected = sessions.MindCallFailed if isinstance(failure, (aiohttp.ClientError, TimeoutError)) else type(failure)
    with pytest.raises(expected):
        asyncio.run(creation.create())
    fresh = [row for sid, row in creation.rows.items() if sid != "previous"]
    assert len(fresh) == 1 and fresh[0]["status"] == "closed"
    assert creation.bindings[("telegram", "123")] == "previous"
    assert creation.mgr._spawn.await_count == 1


def test_success_publishes_only_after_spawn(creation):
    async def spawn(sid, *_args, **_kwargs):
        assert creation.rows[sid]["status"] == "closed"
        assert creation.bindings[("telegram", "123")] == "previous"
    creation.mgr._spawn.side_effect = spawn
    result = asyncio.run(creation.create())
    assert result["status"] == "running"
    assert creation.bindings[("telegram", "123")] == result["id"]
    assert creation.rows["previous"]["status"] == "running"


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


@pytest.mark.parametrize("status, expected", [(401, sessions.MindRefusedCredential),
                                              (409, sessions.MindSpawnNotStarted),
                                              (500, sessions.MindCallFailed)])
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
    with pytest.raises(expected):
        asyncio.run(mgr._spawn("new", "model", resume_sid="conversation", mind_id="test"))
    assert "new" not in mgr._procs
