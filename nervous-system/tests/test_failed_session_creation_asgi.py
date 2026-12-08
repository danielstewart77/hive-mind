"""Private PG, full gateway ASGI middleware and real local mind HTTP transport."""
import asyncio
from unittest.mock import AsyncMock, patch

import aiohttp.web
import httpx
import pytest

from hive_data import core
from hive_data.errors import WriteRejected
from comms.sessions import MindCallFailed
from comms_pg_fixture import (  # noqa: F401
    comms_db, scratch_dsn, make_manager, close_manager, register_mind,
    seed_session, fetchval, fetch,
)
from lucent_api.tests.conftest import an_administrator, put_credential

SECRET = "sentinel-secret-do-not-return"


REASON = "codex is not logged in"


async def local_mind(mode):
    """A mind on a real local socket. ``state["dark"]`` makes it stop answering."""
    accepted, posts, gets, state = {}, [], [], {"dark": False}
    async def spawn(request):
        body = await request.json()
        sid = body["session_id"]
        posts.append(sid)
        if mode == "http4xx_secret":
            return aiohttp.web.Response(status=409, text=SECRET)
        if mode == "http500_secret":
            return aiohttp.web.Response(status=500, text=SECRET)
        if mode == "credential401":
            return aiohttp.web.Response(status=401, text=SECRET)
        if mode == "preflight503":
            return aiohttp.web.json_response(
                {"error": REASON, "debug": SECRET, "reason": "preflight_refused", "spawn_started": False},
                status=503)
        accepted[sid] = {"id": sid, "status": "running", "model": body["model"], "harness": body.get("harness")}
        if mode == "gone_dark":
            state["dark"] = True
        if mode in ("lost_response", "gone_dark"):
            request.transport.close()
        if mode == "timeout_response":
            await asyncio.sleep(11)  # exceeds the real spawn timeout, no fake clock
        return aiohttp.web.json_response({"session_id": sid})
    async def listing(request):
        if state["dark"]:
            request.transport.close()
            return aiohttp.web.Response()
        gets.append(request.path)
        return aiohttp.web.json_response(list(accepted.values()))
    async def end(request):
        if state["dark"]:
            request.transport.close()
            return aiohttp.web.Response()
        posts.append("DELETE")
        accepted.pop(request.match_info["sid"], None)
        return aiohttp.web.json_response({"ok": True})
    app = aiohttp.web.Application()
    app.router.add_post("/sessions", spawn)
    app.router.add_get("/sessions", listing)
    app.router.add_delete("/sessions/{sid}", end)
    runner = aiohttp.web.AppRunner(app)
    await runner.setup()
    site = aiohttp.web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}", accepted, posts, gets, state


CREATE = {"surface": "web", "surface_id": "test", "client_ref": "test", "mind_id": "asgi-mind"}
#: What the person is told, and what the mind was sent, for each way a start fails.
NOT_STARTED = {
    "dns": ("mind_unreachable", 0, False),
    "broker_secret": ("mind_call_failed", 0, False),
    "http4xx_secret": ("spawn_refused", 1, False),
    "credential401": ("gateway_credential_refused", 1, False),
    "preflight503": ("spawn_refused", 1, False),
    # The mind answered that starting failed: it is told to end what it left.
    "http500_secret": ("spawn_refused", 1, True),
}
#: Sent, and nothing came back: the mind may have started it, or still be.
UNCONFIRMED = ("lost_response", "timeout_response", "publication_rollback", "gone_dark")


@pytest.mark.parametrize("mode", [*NOT_STARTED, *UNCONFIRMED])
def test_full_asgi_creation_transport_and_recovery(comms_db, monkeypatch, caplog, mode):
    async def scenario():
        from comms import server, sessions
        mgr = await make_manager(start=False)
        runner, url, accepted, posts, gets, state = await local_mind(mode)
        monkeypatch.setattr(server, "session_mgr", mgr)
        monkeypatch.setattr(mgr, "_remember_mind_name", lambda *args: None)
        monkeypatch.setattr(mgr, "_names_file_failures", lambda: [])
        monkeypatch.setattr(mgr, "_refuse_unavailable_harness", AsyncMock())
        monkeypatch.setattr(mgr, "mind_auth_headers", AsyncMock(return_value={"Authorization": "Bearer test-mind-only"}))
        try:
            owner, key = await an_administrator(admin=False)
            await register_mind("asgi-mind", owner=owner, harness="",
                                gateway_url="http://no-such-mind.invalid:8420" if mode == "dns" else url)
            await seed_session("prior", mind_id="asgi-mind", surface="web", surface_id="test", bind=("web", "test"))
            if mode == "broker_secret":
                monkeypatch.setattr(mgr, "mind_auth_headers", AsyncMock(side_effect=MindCallFailed(SECRET)))
            original = sessions._bind_created_if_unchanged
            async def bind_then_fail(*args):
                await original(*args)
                raise WriteRejected(SECRET)
            binding = "SELECT session_id FROM core.active_sessions WHERE client_ref='test'"
            transport = httpx.ASGITransport(app=server.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test", headers={"Authorization": f"Bearer {key}"}) as client:
                with patch("comms.bootstrap_loader.compose_prompt_blocks", AsyncMock(return_value="soul")):
                    if mode == "publication_rollback":
                        with patch.object(sessions, "_bind_created_if_unchanged", bind_then_fail):
                            response = await client.post("/sessions", json=CREATE)
                    else:
                        response = await client.post("/sessions", json=CREATE)
                    assert response.status_code == 503, response.text
                    assert SECRET not in response.text
                    assert await fetchval(binding) == "prior"
                    rows = await fetch("SELECT id,status FROM core.sessions WHERE id <> 'prior'")
                    if mode in NOT_STARTED:
                        error, sent, told_to_end = NOT_STARTED[mode]
                        # Nothing is left behind, on the gateway or on the mind.
                        assert rows == [] and accepted == {}
                        assert response.json()["error"] == error
                        assert len([p for p in posts if p != "DELETE"]) == sent
                        assert ("DELETE" in posts) is told_to_end
                        if mode == "preflight503":
                            # The mind's own reason reaches the person, and nothing else of the body.
                            assert REASON in response.json()["detail"]
                    else:
                        assert len(rows) == 1 and rows[0]["status"] == "creation_unknown"
                        sid = rows[0]["id"]
                        assert response.json()["session_id"] == sid
                        listed = await client.get("/sessions")
                        assert any(row["id"] == sid for row in listed.json())
                        blocked = await client.post(f"/sessions/{sid}/activate", json={"client_type": "web", "surface": "web", "client_ref": "test"})
                        assert blocked.status_code == 409
                        # A fresh gateway manager models a restart: only the
                        # durable row and the mind's own list are required.
                        restarted = sessions.SessionManager()
                        monkeypatch.setattr(restarted, "mind_auth_headers", AsyncMock(return_value={"Authorization": "Bearer test-mind-only"}))
                        monkeypatch.setattr(restarted, "_remember_mind_name", lambda *args: None)
                        monkeypatch.setattr(restarted, "_names_file_failures", lambda: [])
                        monkeypatch.setattr(restarted, "_refuse_unavailable_harness", AsyncMock())
                        monkeypatch.setattr(server, "session_mgr", restarted)
                        _, outsider_key = await an_administrator(admin=False)
                        denied = await client.post(f"/sessions/{sid}/reconcile-creation",
                                                   headers={"Authorization": f"Bearer {outsider_key}"})
                        assert denied.status_code == 404
                        assert gets == []
                        if mode == "gone_dark":
                            # Asked for again while the mind is still silent: the same
                            # unconfirmed session is named, and no second one is made.
                            again = await client.post("/sessions", json=CREATE)
                            assert again.status_code == 503 and again.json()["session_id"] == sid
                            assert await fetchval("SELECT count(*) FROM core.sessions WHERE id <> 'prior'") == 1
                            assert posts == [sid]
                            # The mind answers again, and it did start the session.
                            state["dark"] = False
                            reconciled = await client.post(f"/sessions/{sid}/reconcile-creation")
                            assert reconciled.status_code == 200, reconciled.text
                            assert reconciled.json()["outcome"] == "started"
                            assert sid in restarted._procs
                            assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", sid) == "running"
                            assert await fetchval(binding) == "prior"
                            assert posts == [sid]  # asked what it runs, never told to start again
                        elif mode == "publication_rollback":
                            # The mind restarted since and runs no such session. So soon
                            # after the start it might only not be running it yet.
                            accepted.clear()
                            early = await client.post(f"/sessions/{sid}/reconcile-creation")
                            assert early.json()["outcome"] == "unknown"
                            assert await fetchval("SELECT count(*) FROM core.sessions WHERE id=$1", sid) == 1
                            # Once a start could no longer be on its way, it did not start.
                            monkeypatch.setattr(sessions, "_CREATION_SETTLES_AFTER_S", 0.0)
                            reconciled = await client.post(f"/sessions/{sid}/reconcile-creation")
                            assert reconciled.status_code == 200, reconciled.text
                            assert reconciled.json()["outcome"] == "not_started"
                            assert await fetchval("SELECT count(*) FROM core.sessions WHERE id=$1", sid) == 0
                            assert await fetchval(binding) == "prior"
                        else:
                            # Nothing came back, and the mind did start it. It was never
                            # told to end it, and says so when asked what it runs.
                            assert posts == [sid] and sid in accepted
                            reconciled = await client.post(f"/sessions/{sid}/reconcile-creation")
                            assert reconciled.json()["outcome"] == "started"
                            assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", sid) == "running"
                            assert await fetchval(binding) == "prior"
                assert SECRET not in caplog.text
        finally:
            mgr._procs.clear()
            mgr._mind_ids.clear()
            await runner.cleanup()
            await close_manager(mgr)
    asyncio.run(scenario())


def test_actual_mind_asgi_preflight_and_bearer_refuse_before_adapter(monkeypatch):
    from types import SimpleNamespace
    from core import mind_key
    monkeypatch.setenv("MIND_KEY", "private-test-mind-key")
    # Import may bridge service env names; tests must not mutate the runner's
    # gateway fixture environment as an incidental import side effect.
    monkeypatch.setattr(mind_key, "apply_environment", lambda: None)
    monkeypatch.setattr(mind_key, "refresh", lambda: None)
    from minds import mind_server
    adapter = SimpleNamespace(start_session=AsyncMock(), SESSIONS={})
    monkeypatch.setattr(mind_server, "ADAPTERS", {"dsh": adapter})
    preflight = AsyncMock(return_value=REASON)
    monkeypatch.setattr(mind_server, "preflight", preflight)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mind_server.app), base_url="http://mind.test") as client:
            refused = await client.post("/sessions", json={"session_id": "new", "model": "model", "harness": "dsh"})
            assert refused.status_code == 401
            preflight.assert_not_awaited()
            credential = mind_key.gateway_credential("private-test-mind-key")
            response = await client.post("/sessions", headers={"Authorization": f"Bearer {credential}"}, json={"session_id": "new", "model": "model", "harness": "dsh"})
            assert response.status_code == 503, response.text
            assert response.json()["spawn_started"] is False
            assert response.json()["reason"] == "preflight_refused"
            # In the harness's own words, so whoever asked is told what to fix.
            assert response.json()["error"] == REASON
            adapter.start_session.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["unauthorized", "foreign_owner", "forbidden_sender", "invalid_color", "invalid_model", "missing_model", "unavailable_harness", "valid_owner"])
def test_full_asgi_creation_authorization_and_validation(comms_db, monkeypatch, case):
    async def scenario():
        from comms import server
        mgr = await make_manager(start=False)
        monkeypatch.setattr(server, "session_mgr", mgr)
        monkeypatch.setattr(mgr, "_remember_mind_name", lambda *args: None)
        monkeypatch.setattr(mgr, "_names_file_failures", lambda: [])
        monkeypatch.setattr(mgr, "_refuse_unavailable_harness", AsyncMock())
        spawns = AsyncMock()
        monkeypatch.setattr(mgr, "_spawn", spawns)
        try:
            owner, key = await an_administrator(admin=False)
            await register_mind("auth-mind", owner=owner, harness="",
                                model="" if case == "missing_model" else "sonnet")
            if case == "unavailable_harness":
                monkeypatch.setattr(mgr, "_refuse_unavailable_harness", AsyncMock(side_effect=ValueError("Harness unavailable")))
            headers = {"Authorization": f"Bearer {key}"}
            if case == "unauthorized": headers = {}
            if case == "foreign_owner":
                _, foreign = await an_administrator(admin=False)
                headers = {"Authorization": f"Bearer {foreign}"}
            body = {"surface": "web", "surface_id": "test", "client_ref": "test", "mind_id": "auth-mind"}
            if case == "forbidden_sender": body.update(surface="telegram", surface_id="unlinked")
            if case == "invalid_color": body["color"] = "not-a-color"
            if case == "invalid_model": body["model"] = {}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app, raise_app_exceptions=False), base_url="http://gateway.test", headers=headers) as client:
                with patch("comms.bootstrap_loader.compose_prompt_blocks", AsyncMock(return_value="soul")):
                    response = await client.post("/sessions", json=body)
                expected = {"unauthorized": 401, "foreign_owner": 404, "forbidden_sender": 404, "invalid_color": 400, "invalid_model": 422, "missing_model": 500, "unavailable_harness": 500, "valid_owner": 200}[case]
                assert response.status_code == expected, response.text
                assert await fetchval("SELECT count(*) FROM core.sessions") == (1 if case == "valid_owner" else 0)
                assert spawns.await_count == (1 if case == "valid_owner" else 0)
        finally:
            await close_manager(mgr)
    asyncio.run(scenario())
