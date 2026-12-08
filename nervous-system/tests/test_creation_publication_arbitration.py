"""Real PG arbitration/cancellation at the creation publication boundary."""
import asyncio
from unittest.mock import AsyncMock, patch

import asyncpg
import pytest
from comms import sessions
from hive_data import core
from comms_pg_fixture import (  # noqa: F401
    comms_db, scratch_dsn, make_manager, close_manager, register_mind,
    seed_session, fetchval,
)


@pytest.mark.parametrize("case", ["two_successful_creators", "activation_wins", "prior_deleted", "deleted_while_starting", "publication_cancel", "zero_row_publication"])
def test_newer_binding_wins_and_cancelled_publication_stays_discoverable(comms_db, case):
    async def scenario():
        mgr = await make_manager(start=False)
        entered, release = asyncio.Event(), asyncio.Event()
        spawned = []
        task = None
        original = sessions._bind_created_if_unchanged
        try:
            await register_mind("arbiter", harness="", gateway_url="http://127.0.0.1:9")
            await seed_session("prior", mind_id="arbiter", bind=("web", "test"))
            await seed_session("newer", mind_id="arbiter")

            async def spawn(sid, *args, **kwargs):
                spawned.append(sid)
                if len(spawned) == 1 and case not in ("publication_cancel", "zero_row_publication"):
                    entered.set()
                    await release.wait()

            async def hold_publication(*args):
                result = await original(*args)
                entered.set()
                if case == "zero_row_publication":
                    # A real zero-row conditional update, not a success-shaped
                    # stub: alter the expected status inside the transaction.
                    await core.update_session(args[3], status="idle", unit=args[0])
                else:
                    await release.wait()
                return result

            with patch("comms.bootstrap_loader.compose_prompt_blocks", AsyncMock(return_value="soul")), \
                    patch.object(mgr, "_spawn", spawn), \
                    patch.object(mgr, "_refuse_unavailable_harness", AsyncMock()), \
                    patch.object(mgr, "_remember_mind_name", lambda *args: None), \
                    patch.object(mgr, "_names_file_failures", lambda: []):
                with patch.object(sessions, "_bind_created_if_unchanged", hold_publication if case in ("publication_cancel", "zero_row_publication") else original):
                    task = asyncio.create_task(mgr.create_session("web", "test", "test", mind_id="arbiter"))
                    await asyncio.wait_for(entered.wait(), 5)
                    if case == "zero_row_publication":
                        with pytest.raises(sessions.MindCreationPending):
                            await task
                        assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", spawned[0]) == "creation_unknown"
                        assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='test'") == "prior"
                    elif case == "publication_cancel":
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                        assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", spawned[0]) == "creation_unknown"
                        assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='test'") == "prior"
                    elif case == "deleted_while_starting":
                        # The owner deletes the session while the mind is starting it.
                        # The mind has started it by the time that is noticed, so it is
                        # told to end it, and the answer names no session that is gone.
                        connection = await asyncpg.connect(comms_db)
                        try:
                            await connection.execute("DELETE FROM core.sessions WHERE id=$1", spawned[0])
                        finally:
                            await connection.close()
                        with patch.object(mgr, "_kill_process", AsyncMock()) as told_to_end:
                            release.set()
                            with pytest.raises(sessions.MindSpawnNotStarted) as caught:
                                await asyncio.wait_for(task, 5)
                        assert not isinstance(caught.value, sessions.MindCreationPending)
                        told_to_end.assert_awaited_once_with(spawned[0])
                        assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='test'") == "prior"
                    else:
                        if case == "two_successful_creators":
                            second = await mgr.create_session("web", "test", "test", mind_id="arbiter")
                            expected = second["id"]
                            assert second["status"] == "running"
                        else:
                            connection = await asyncpg.connect(comms_db)
                            try:
                                if case == "prior_deleted":
                                    # The conversation the surface held is deleted while the mind
                                    # starts the new one, and its binding goes with it. Nobody
                                    # chose anything newer, so the new session takes the surface.
                                    await connection.execute("DELETE FROM core.sessions WHERE id='prior'")
                                else:
                                    await connection.execute("UPDATE core.active_sessions SET session_id='newer' WHERE client_ref='test'")
                            finally:
                                await connection.close()
                            expected = spawned[0] if case == "prior_deleted" else "newer"
                        release.set()
                        first = await asyncio.wait_for(task, 5)
                        # The one that did not get the surface is still a session the mind
                        # started: it runs and can be spoken to by its id.
                        assert first["status"] == "running"
                        assert await fetchval("SELECT session_id FROM core.active_sessions WHERE client_ref='test'") == expected
                        assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", spawned[0]) == "running"
        finally:
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await close_manager(mgr)
    asyncio.run(scenario())
