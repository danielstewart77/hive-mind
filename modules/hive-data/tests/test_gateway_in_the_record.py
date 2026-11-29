"""Story 947: an upgrade enters the gateway in the one record of keys where
the memory store reads, once, and leaves an entry already there alone. Against
the real scratch Postgres, read back on a plain driver connection."""
from __future__ import annotations

import asyncpg

import hive_data
from hive_data import access, migrate

from tests._scratch import claimed_database
from tests.conftest import ADMIN_DSN

KEY = "the-gateways-existing-key"


async def _hive_before_step_23(dsn):
    every = migrate.steps()
    await migrate.apply(dsn, chosen=[s for s in every if s.version <= 22])


async def _sql(dsn, sql, *args):
    c = await asyncpg.connect(dsn)
    try:
        return await c.fetch(sql, *args)
    finally:
        await c.close()


async def test_upgrade_enters_the_gateway_once_and_a_second_run_changes_nothing(monkeypatch):
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await _hive_before_step_23(dsn)
        await _sql(dsn, "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at) "
                        "VALUES ('hive-comms', 'daniel', 'service', $1, 1)", access.digest(KEY))
        assert (await migrate.apply(dsn))["applied"] == [23]
        rows = await _sql(dsn, "SELECT holder, role, token_sha FROM core.credentials "
                               "WHERE holder = 'hive-comms'")
        assert [(r["holder"], r["role"], r["token_sha"]) for r in rows] == [
            ("hive-comms", "service", access.digest(KEY))]

        monkeypatch.setenv(hive_data.config.DSN_VAR, dsn)
        await hive_data.connect()
        try:
            found = await access.key_for(KEY, service="memory")
        finally:
            await hive_data.close(drain_timeout=5.0)
        assert (found.holder, found.role) == ("hive-comms", "service")

        before = await _sql(dsn, "SELECT * FROM core.credentials ORDER BY holder")
        assert (await migrate.apply(dsn))["applied"] == []
        assert await _sql(dsn, "SELECT * FROM core.credentials ORDER BY holder") == before


async def test_an_entry_already_made_by_hand_is_left_exactly_as_it_is():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await _hive_before_step_23(dsn)
        await _sql(dsn, "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at) "
                        "VALUES ('hive-comms', 'daniel', 'service', $1, 1)", access.digest(KEY))
        await _sql(dsn, "INSERT INTO core.credentials (holder, username, role, token_sha, created_at) "
                        "VALUES ('hive-comms', 'daniel', 'service', $1, 5)", access.digest("by-hand"))
        before = await _sql(dsn, "SELECT * FROM core.credentials ORDER BY holder")

        await migrate.apply(dsn)

        assert await _sql(dsn, "SELECT * FROM core.credentials ORDER BY holder") == before


async def test_a_cut_off_gateway_entry_is_not_brought_back_and_no_other_service_moves():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await _hive_before_step_23(dsn)
        await _sql(dsn, "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at, revoked_at) "
                        "VALUES ('hive-comms', 'daniel', 'service', $1, 1, 2)", access.digest(KEY))
        await _sql(dsn, "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at) "
                        "VALUES ('hive-site', 'daniel', 'service', $1, 1)", access.digest("site"))

        await migrate.apply(dsn)

        assert await _sql(dsn, "SELECT holder FROM core.credentials WHERE role = 'service'") == []


def _run_installer_script(dsn, holders):
    """The installer's own database script, exactly as the container runs it."""
    import io, json, contextlib, sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from installer import hive_api
    payload = {"dsn": dsn, "op": "gateway", "args": {"holders": holders, "username": "daniel"}}
    source = f"import json\nPAYLOAD = json.loads({json.dumps(json.dumps(payload))})\n{hive_api.SCRIPT}"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        exec(compile(source, "installer-script", "exec"), {"__name__": "__script__"})
    return json.loads(out.getvalue().strip().splitlines()[-1])


async def test_a_fresh_install_enters_the_gateway_and_a_rerun_or_a_hand_entry_changes_nothing():
    import asyncio
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await migrate.apply(dsn)
        first = await asyncio.to_thread(_run_installer_script, dsn, {"hive-comms": KEY})
        assert first == {"done": {"hive-comms": "minted"}, "error": None}
        rows = await _sql(dsn, "SELECT holder, role, token_sha FROM core.credentials")
        assert [(r["holder"], r["role"], r["token_sha"]) for r in rows] == [
            ("hive-comms", "service", access.digest(KEY))]
        before = await _sql(dsn, "SELECT * FROM core.credentials")

        again = await asyncio.to_thread(_run_installer_script, dsn, {"hive-comms": KEY})
        other = await asyncio.to_thread(_run_installer_script, dsn, {"hive-comms": "a-different-key"})

        assert again["error"] is None and other["error"] is None
        assert again["done"] == other["done"] == {"hive-comms": "kept"}
        assert await _sql(dsn, "SELECT * FROM core.credentials") == before
