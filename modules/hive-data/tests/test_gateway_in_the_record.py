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
        applied = (await migrate.apply(dsn))["applied"]
        # The gateway step and the steps after it, then nothing but pull
        # request 501's 0028_stop_outcome.sql, which merges before the
        # access steps of feature 2.52, then the access steps closing the
        # list: on this branch alone 27 is followed by 29, and once 501
        # has merged 28 sits between them.
        assert applied[:5] == [23, 24, 25, 26, 27]
        assert applied[5:-2] in ([], [28])
        assert applied[-2:] == [29, 30]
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
        assert again["done"] == {"hive-comms": "kept"}
        assert other["done"]["hive-comms"].startswith("kept, but its key is not")
        assert await _sql(dsn, "SELECT * FROM core.credentials") == before


async def test_an_old_entry_written_in_capitals_is_copied_in_lower_case():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await _hive_before_step_23(dsn)
        await _sql(dsn, "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at) "
                        "VALUES ('Hive-Comms', 'daniel', 'service', $1, 1)", access.digest(KEY))

        await migrate.apply(dsn)

        rows = await _sql(dsn, "SELECT holder FROM core.credentials")
        assert [r["holder"] for r in rows] == ["hive-comms"]


async def test_the_installer_says_when_the_kept_entry_is_not_the_gateways_key_and_stops_on_a_cut_off_one():
    import asyncio
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await migrate.apply(dsn)
        await _sql(dsn, "INSERT INTO core.credentials (holder, username, role, token_sha, created_at) "
                        "VALUES ('hive-comms', 'daniel', 'service', $1, 1)", access.digest("by-hand"))
        mismatch = await asyncio.to_thread(_run_installer_script, dsn, {"hive-comms": KEY})
        matching = await asyncio.to_thread(_run_installer_script, dsn, {"hive-comms": "by-hand"})
        await _sql(dsn, "UPDATE core.credentials SET revoked_at = 2 WHERE holder = 'hive-comms'")
        cut_off = await asyncio.to_thread(_run_installer_script, dsn, {"hive-comms": "by-hand"})

        assert mismatch["error"] is None and "not the one the gateway presents" in mismatch["done"]["hive-comms"]
        assert matching["done"] == {"hive-comms": "kept"}
        assert cut_off["error"] and "cut off" in cut_off["error"]
