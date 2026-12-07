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
                assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", sid) == "closed"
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
                assert await fetchval("SELECT status FROM core.sessions WHERE id=$1", spawned[0]) == "closed"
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
