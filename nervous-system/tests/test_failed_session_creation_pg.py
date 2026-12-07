"""Real persistence regressions, only via the shared claimed scratch database."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from comms.sessions import MindCallFailed, MindSpawnNotStarted
from comms_pg_fixture import (  # noqa: F401 -- fixture dependencies
    comms_db, scratch_dsn, close_manager, make_manager, register_mind,
    seed_session, fetch, fetchval,
)
from hive_data import core


@pytest.mark.parametrize("variant", ["compose", "connection", "refusal", "lost_response",
                                     "cancel", "concurrent_rebind", "success"])
def test_creation_failure_and_publication_with_real_persistence(comms_db, variant):
    async def scenario():
        mgr = await make_manager(start=False)
        spawned = []
        try:
            await register_mind("regression", harness="", gateway_url="http://127.0.0.1:9")
            await seed_session("previous", mind_id="regression", bind=("telegram", "123"))

            async def compose(**kwargs):
                if variant == "compose":
                    raise ValueError("bootstrap refused")
                return "soul"

            async def spawn(sid, *_args, **_kwargs):
                spawned.append(sid)
                assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", sid) == "starting"
                assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_type='telegram' AND client_ref='123'") == "previous"
                if variant == "connection":
                    raise aiohttp.ClientConnectorError(
                        SimpleNamespace(host="invalid", port=1, ssl=False), OSError("DNS"))
                if variant in ("refusal", "concurrent_rebind"):
                    if variant == "concurrent_rebind":
                        await seed_session("concurrent", mind_id="regression")
                        await core.bind_surface(client_type="telegram", client_ref="123", session_id="concurrent")
                    raise MindSpawnNotStarted("explicit refusal")
                if variant == "lost_response":
                    raise aiohttp.ServerDisconnectedError()
                if variant == "cancel":
                    raise asyncio.CancelledError()

            with patch("comms.bootstrap_loader.compose_prompt_blocks", compose), \
                    patch.object(mgr, "_spawn", spawn), \
                    patch.object(mgr, "_refuse_unavailable_harness", AsyncMock()), \
                    patch.object(mgr, "_remember_mind_name", lambda *args: None), \
                    patch.object(mgr, "_names_file_failures", lambda: []):
                call = mgr.create_session("telegram", "123", "123", mind_id="regression")
                if variant == "success":
                    result = await call
                    assert result["status"] == "running"
                else:
                    expected = ValueError if variant == "compose" else (
                        asyncio.CancelledError if variant == "cancel" else MindCallFailed)
                    with pytest.raises(expected):
                        await call

            rows = await fetch("SELECT id,status FROM core.sessions ORDER BY id")
            assert {row["id"]: row["status"] for row in rows}["previous"] == "running"
            binding = await fetchval("SELECT session_id FROM core.active_sessions WHERE client_type='telegram' AND client_ref='123'")
            if variant == "success":
                assert binding == spawned[0]
                assert len(rows) == 2
            elif variant in ("lost_response", "cancel"):
                assert binding == "previous"
                assert len(rows) == 2
                assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", spawned[0]) == "creation_unknown"
            elif variant == "concurrent_rebind":
                assert binding == "concurrent"
                assert {row["id"] for row in rows} == {"previous", "concurrent"}
            else:
                assert binding == "previous"
                assert len(rows) == 1
            assert len(spawned) == (0 if variant == "compose" else 1)
        finally:
            await close_manager(mgr)

    asyncio.run(scenario())


@pytest.mark.parametrize("race", ["separate_connection_rebind", "prior_deleted",
                                  "two_creators_initially_absent", "publication_rollback"])
def test_deferred_binding_races_and_transaction_rollback(comms_db, race):
    """Barriers hold the first spawn, not sleeps or locks on absent rows.

    No predecessor needs restoring: failed creation never published a binding.
    A separate connection can repoint/delete the old binding during bootstrap.
    """
    import asyncpg

    async def scenario():
        mgr = await make_manager(start=False)
        reached_spawn = asyncio.Event()
        release_spawn = asyncio.Event()
        spawned = []
        task = None
        from comms import sessions
        original_bind = sessions._bind_created_if_unchanged
        try:
            await register_mind("race-mind", harness="", gateway_url="http://127.0.0.1:9")
            if race != "two_creators_initially_absent":
                await seed_session("prior", mind_id="race-mind", bind=("telegram", "123"))
            if race == "separate_connection_rebind":
                await seed_session("newer", mind_id="race-mind")

            async def spawn(sid, *_args, **_kwargs):
                spawned.append(sid)
                if race == "publication_rollback":
                    return
                if len(spawned) == 1:
                    reached_spawn.set()
                    await release_spawn.wait()
                    raise MindSpawnNotStarted("first creator refused")

            async def bind_then_fail(*args):
                await original_bind(*args)
                raise RuntimeError("injected after binding, before publication commit")

            with patch("comms.bootstrap_loader.compose_prompt_blocks", AsyncMock(return_value="soul")), \
                    patch.object(mgr, "_spawn", spawn), \
                    patch.object(mgr, "_refuse_unavailable_harness", AsyncMock()), \
                    patch.object(mgr, "_remember_mind_name", lambda *args: None), \
                    patch.object(mgr, "_names_file_failures", lambda: []):
                if race == "publication_rollback":
                    with patch.object(sessions, "_bind_created_if_unchanged", bind_then_fail):
                        with pytest.raises(RuntimeError, match="injected after binding"):
                            await mgr.create_session("telegram", "123", "123", mind_id="race-mind")
                    # UPDATE status and binding share one transaction: neither
                    # half-publishes even after both statements have executed.
                    assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", spawned[0]) == "starting"
                    assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='123'") == "prior"
                else:
                    task = asyncio.create_task(mgr.create_session(
                        "telegram", "123", "123", mind_id="race-mind"))
                    await asyncio.wait_for(reached_spawn.wait(), timeout=5)
                    if race == "two_creators_initially_absent":
                        second = await mgr.create_session("telegram", "123", "123", mind_id="race-mind")
                        expected = second["id"]
                    else:
                        # This is an actual other driver connection, not an
                        # in-memory callback pretending to arbitrate a row.
                        connection = await asyncpg.connect(comms_db)
                        try:
                            if race == "prior_deleted":
                                await connection.execute("DELETE FROM core.sessions WHERE id='prior'")
                                expected = None
                            else:
                                await connection.execute("UPDATE core.active_sessions SET session_id='newer' WHERE client_ref='123'")
                                expected = "newer"
                        finally:
                            await connection.close()
                    release_spawn.set()
                    with pytest.raises(MindSpawnNotStarted):
                        await asyncio.wait_for(task, timeout=5)
                    assert await fetchval("SELECT count(*) FROM core.sessions WHERE id=$1", spawned[0]) == 0
                    assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='123'") == expected
                    # Repeated local cleanup is idempotent and cannot erase C.
                    await core.delete_session(spawned[0])
                    assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='123'") == expected
                    if race == "prior_deleted":
                        assert await fetchval("SELECT count(*) FROM core.sessions WHERE id='prior'") == 0
                    if race == "two_creators_initially_absent":
                        assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", expected) == "running"
        finally:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await close_manager(mgr)

    asyncio.run(scenario())
