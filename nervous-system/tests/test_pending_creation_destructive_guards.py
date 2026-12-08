"""Full ASGI/private PG guard regressions, with accepted publication rollback."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException
from hive_data import core
from hive_data.errors import WriteRejected
from comms import sessions
from comms_pg_fixture import (  # noqa: F401
    comms_db, scratch_dsn, make_manager, close_manager, register_mind,
    seed_session, fetchval,
)
from lucent_api.tests.conftest import an_administrator
from .test_failed_session_creation_asgi import local_mind


@pytest.mark.parametrize("status", sessions._CREATION_PENDING)
@pytest.mark.parametrize("controller", ["cached_rollback", "fresh_manager"])
def test_pending_destructive_routes_have_no_side_effects(comms_db, monkeypatch, status, controller):
    async def scenario():
        from comms import server
        initial = await make_manager(start=False)
        runner, url, accepted, traffic, gets, _ = await local_mind("publication_rollback")
        mgr = initial
        monkeypatch.setattr(server, "session_mgr", initial)
        monkeypatch.setattr(initial, "_remember_mind_name", lambda *args: None)
        monkeypatch.setattr(initial, "_names_file_failures", lambda: [])
        monkeypatch.setattr(initial, "_refuse_unavailable_harness", AsyncMock())
        monkeypatch.setattr(initial, "mind_auth_headers", AsyncMock(return_value={"Authorization": "Bearer private-test"}))
        try:
            owner, key = await an_administrator(admin=False)
            _, foreign = await an_administrator(admin=False)
            await register_mind("guard-mind", owner=owner, harness="", gateway_url=url)
            await seed_session("prior", mind_id="guard-mind", surface="web", surface_id="test", bind=("web", "test"))
            original = sessions._bind_created_if_unchanged
            async def rollback(*args):
                await original(*args)
                raise WriteRejected("injected publication rollback")
            transport = httpx.ASGITransport(app=server.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as client:
                owner_headers = {"Authorization": f"Bearer {key}"}
                with patch("comms.bootstrap_loader.compose_prompt_blocks", AsyncMock(return_value="soul")), \
                        patch.object(sessions, "_bind_created_if_unchanged", rollback):
                    created = await client.post("/sessions", headers=owner_headers,
                        json={"surface": "web", "surface_id": "test", "client_ref": "test", "mind_id": "guard-mind"})
                assert created.status_code == 503
                sid = created.json()["session_id"]
                assert sid in accepted and sid in initial._procs
                assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", sid) == "creation_unknown"
                if status == "starting":
                    # Same accepted UUID represents the pre-publication phase.
                    await core.update_session(sid, status="starting")
                if controller == "fresh_manager":
                    mgr = sessions.SessionManager()
                    monkeypatch.setattr(server, "session_mgr", mgr)
                    assert sid not in mgr._procs
                else:
                    assert sid in mgr._procs
                existing_rc = object()
                mgr._rc_procs[sid] = existing_rc
                baseline_traffic = list(traffic)
                baseline_gets = list(gets)
                kill = AsyncMock(side_effect=AssertionError("process kill"))
                teardown = AsyncMock(side_effect=AssertionError("RC teardown"))
                launch = AsyncMock(side_effect=AssertionError("CLI launch"))
                respawn = AsyncMock(side_effect=AssertionError("remote respawn"))
                model_lookup = AsyncMock(side_effect=AssertionError("effort lookup before guard"))
                with patch.object(mgr, "_kill_process", kill), \
                        patch.object(mgr, "kill_rc_process", teardown), \
                        patch.object(mgr, "_spawn", respawn), \
                        patch.object(mgr, "_current_model_row", model_lookup), \
                        patch.object(asyncio, "create_subprocess_exec", launch):
                    for headers, expected in ((owner_headers, 409), ({}, 401),
                                              ({"Authorization": f"Bearer {foreign}"}, 404)):
                        for method, suffix in (("POST", "interrupt"), ("POST", "remote-control"),
                                               ("DELETE", "remote-control")):
                            response = await client.request(method, f"/sessions/{sid}/{suffix}", headers=headers)
                            assert response.status_code == expected, response.text
                            if expected == 409:
                                assert response.json()["detail"].startswith("This session's start was never confirmed")
                    with pytest.raises(HTTPException) as effort:
                        await mgr.set_effort(sid, "default")
                    assert effort.value.status_code == 409
                    kill.assert_not_awaited()
                    teardown.assert_not_awaited()
                    launch.assert_not_awaited()
                    respawn.assert_not_awaited()
                    model_lookup.assert_not_awaited()
                assert traffic == baseline_traffic == [sid]  # no further POST/DELETE
                assert gets == baseline_gets
                assert mgr._rc_procs[sid] is existing_rc
                assert mgr._interrupts_asked == {} and mgr._interrupts_settling == {}
                assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", sid) == status
                assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='test'") == "prior"
                # And it can be removed. Its owner deletes it like any other
                # session: the mind is told to end it, and the row goes.
                mgr._rc_procs.pop(sid, None)
                removed = await client.delete(f"/sessions/{sid}", headers=owner_headers)
                assert removed.status_code == 200, removed.text
                assert await fetchval("SELECT count(*) FROM core.sessions WHERE id=$1", sid) == 0
                assert traffic == [sid, "DELETE"] and sid not in accepted
                assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='test'") == "prior"
        finally:
            mgr._procs.clear()
            mgr._mind_ids.clear()
            mgr._rc_procs.clear()
            initial._procs.clear()
            initial._mind_ids.clear()
            initial._rc_procs.clear()
            await runner.cleanup()
            await close_manager(initial)
    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["interrupt", "remote-control", "stop-remote-control"])
def test_acknowledged_owner_routes_still_work(comms_db, monkeypatch, action):
    async def scenario():
        from comms import server
        mgr = await make_manager(start=False)
        monkeypatch.setattr(server, "session_mgr", mgr)
        fake_rc = SimpleNamespace(pid=2_000_000_000, returncode=0,
                                  stdout=SimpleNamespace(readline=AsyncMock(return_value=b"https://claude.ai/code/private-test\n")))
        launch = AsyncMock(return_value=fake_rc)
        try:
            owner, key = await an_administrator(admin=False)
            await register_mind("running-mind", owner=owner, harness="")
            sid = await seed_session("acknowledged", mind_id="running-mind", surface="web", surface_id="test")
            if action != "interrupt":
                mgr._rc_procs[sid] = SimpleNamespace(returncode=0)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://gateway.test",
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                with patch.object(asyncio, "create_subprocess_exec", launch):
                    if action == "stop-remote-control":
                        response = await client.delete(f"/sessions/{sid}/remote-control")
                    else:
                        response = await client.post(f"/sessions/{sid}/{action}")
                    assert response.status_code == 200, response.text
                    assert launch.await_count == (1 if action == "remote-control" else 0)
        finally:
            mgr._rc_procs.clear()
            await close_manager(mgr)
    asyncio.run(scenario())
