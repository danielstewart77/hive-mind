"""`hive_data.migrate`: what an installer runs against a database.

Every test takes a database of its own: each one starts from a different
state of the world — empty, holding only `core`, a hive applied before the
record existed — and the suite's shared scratch database is already a
finished one.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

import hive_data
from hive_data import core, migrate, schema, watches
from hive_data.errors import (MigrationFailed, MigrationRefused,
                              SchemaMismatch, StopOutcomeNarrow, ValueRefused)
from hive_data.schema import COLUMNS, bare, schema_of

from tests._scratch import claimed_database

#: Every step after the four baseline files. A hive the baseline reached
#: before the record existed is adopted for those four and still runs these.
LATER = [s.version for s in migrate.steps() if s.version > 4]
from tests.conftest import (
    ADMIN_DSN, BOARD_SCHEMA_SQL, MEMORY_SCHEMA_SQL, NO_SERVER, SCHEMA_SQL,
    TOOLS_SCHEMA_SQL)

pytestmark = pytest.mark.skipif(not ADMIN_DSN, reason=NO_SERVER)


async def _missing_tables(dsn: str) -> list[str]:
    connection = await asyncpg.connect(dsn)
    try:
        rows = await connection.fetch(
            "SELECT n.nspname || '.' || c.relname AS t FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'r'")
    finally:
        await connection.close()
    have = {r["t"] for r in rows}
    return sorted(f"{schema_of(t)}.{bare(t)}" for t in COLUMNS
                  if f"{schema_of(t)}.{bare(t)}" not in have)


async def test_an_empty_database_gets_every_declared_table_and_a_second_apply_keeps_every_row():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        first = await migrate.apply(dsn)
        assert await _missing_tables(dsn) == []
        assert {schema_of(t) for t in COLUMNS} == {
            "core", "memory", "tools", "board", "staff"}
        assert first["applied"] == [s.version for s in migrate.steps()]

        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(
                "INSERT INTO core.conversations (id, created_at) "
                "VALUES ('kept', 1)")
            again = await migrate.apply(dsn)
            assert again["applied"] == [] and again["adopted"] == []
            assert await connection.fetchval(
                "SELECT count(*) FROM core.conversations "
                "WHERE id = 'kept'") == 1
        finally:
            await connection.close()


async def test_a_hive_applied_before_the_record_is_adopted_without_running_a_step():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            for path in (SCHEMA_SQL, MEMORY_SCHEMA_SQL, TOOLS_SCHEMA_SQL,
                         BOARD_SCHEMA_SQL):
                await connection.execute(path.read_text())
            await connection.execute(
                "INSERT INTO core.conversations (id, created_at) "
                "VALUES ('kept', 1)")
            out = await migrate.apply(dsn)
            assert out["applied"] == LATER
            assert out["adopted"] == [1, 2, 3, 4]
            assert await connection.fetchval(
                "SELECT count(*) FROM core.conversations") == 1
        finally:
            await connection.close()


async def test_a_database_holding_only_core_is_completed():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
        finally:
            await connection.close()
        out = await migrate.apply(dsn)
        assert out["adopted"] == [1]
        assert out["applied"] == [2, 3, 4, *LATER]
        assert await _missing_tables(dsn) == []


async def test_a_newer_step_is_applied_to_a_current_hive_and_recorded():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await migrate.apply(dsn)
        newer = migrate.Step(
            99, "probe", "CREATE TABLE core.probe_step (x integer);")
        out = await migrate.apply(dsn, chosen=migrate.steps() + [newer])
        assert out["applied"] == [99] and out["version"] == 99
        connection = await asyncpg.connect(dsn)
        try:
            assert await connection.fetchval(
                "SELECT to_regclass('core.probe_step') IS NOT NULL")
        finally:
            await connection.close()
        report = await migrate.check(dsn, chosen=migrate.steps() + [newer])
        assert report["ok"] and report["pending"] == []


async def test_a_failing_step_leaves_nothing_of_itself_and_the_earlier_steps_recorded():
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        broken = migrate.Step(
            99, "broken",
            "CREATE TABLE core.half_done (x integer); SELECT 1/0;")
        with pytest.raises(MigrationFailed) as failed:
            await migrate.apply(dsn, chosen=migrate.steps() + [broken])
        assert failed.value.version == 99
        assert failed.value.applied == [1, 2, 3, 4, *LATER]
        connection = await asyncpg.connect(dsn)
        try:
            assert not await connection.fetchval(
                "SELECT to_regclass('core.half_done') IS NOT NULL")
        finally:
            await connection.close()
        report = await migrate.check(dsn, chosen=migrate.steps() + [broken])
        assert report["recorded"] == [1, 2, 3, 4, *LATER]
        assert report["pending"] == [{"version": 99, "name": "broken"}]


def _as(dsn: str, user: str, password: str) -> str:
    parts = urlsplit(dsn)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urlunsplit(parts._replace(netloc=f"{user}:{password}@{host}"))


async def test_a_role_that_may_not_add_vector_is_refused_before_anything_is_written():
    role = f"hive_data_test_role_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    server = await asyncpg.connect(ADMIN_DSN)
    await server.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    try:
        async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
            admin = await asyncpg.connect(dsn)
            try:
                assert not await admin.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_extension "
                    "WHERE extname = 'vector')")
                # Everything an ordinary owner would hold, so the one thing
                # missing is the superuser `vector` demands.
                name = await admin.fetchval("SELECT current_database()")
                await admin.execute(
                    f'GRANT CREATE ON DATABASE "{name}" TO {role}')
                await admin.execute(
                    f"GRANT CREATE ON SCHEMA public TO {role}")
                as_role = _as(dsn, role, password)

                report = await migrate.check(as_role)
                assert not report["ok"]
                assert any("vector" in p for p in report["problems"])
                with pytest.raises(MigrationRefused) as refused:
                    await migrate.apply(as_role)
                assert any("vector" in p for p in refused.value.problems)

                assert await admin.fetchval(
                    "SELECT count(*) FROM pg_namespace WHERE nspname = "
                    "ANY($1)",
                    ["core", "memory", "tools", "board",
                     migrate.RECORD_SCHEMA]) == 0
                await admin.execute(
                    f"REVOKE ALL ON SCHEMA public FROM {role}")
            finally:
                await admin.close()
    finally:
        try:
            await server.execute(f"DROP ROLE IF EXISTS {role}")
        finally:
            await server.close()


async def test_a_later_step_needing_create_or_references_is_refused_up_front():
    """A step after the baseline that makes a schema needs CREATE on the
    database, and one with a key into an existing table needs REFERENCES on
    it. Both are reported by `check` rather than failing halfway through."""
    role = f"hive_data_test_role_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    newer = migrate.Step(
        99, "keyed",
        "CREATE SCHEMA keyed; CREATE TABLE keyed.t "
        "(s text REFERENCES core.sessions(id));")
    server = await asyncpg.connect(ADMIN_DSN)
    await server.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    try:
        async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
            await migrate.apply(dsn)
            admin = await asyncpg.connect(dsn)
            try:
                # Enough to read the record, and nothing else.
                await admin.execute(
                    f"GRANT USAGE ON SCHEMA {migrate.RECORD_SCHEMA} TO {role}; "
                    f"GRANT SELECT ON {migrate.RECORD} TO {role}")
            finally:
                await admin.close()
            as_role = _as(dsn, role, password)

            report = await migrate.check(as_role,
                                         chosen=migrate.steps() + [newer])

            assert not report["ok"]
            assert any("no CREATE on database" in p
                       for p in report["problems"])
            assert any("REFERENCES on core.sessions" in p
                       for p in report["problems"])
    finally:
        try:
            await server.execute(f"DROP ROLE IF EXISTS {role}")
        finally:
            await server.close()


async def test_a_step_creating_a_role_is_refused_up_front_without_createrole():
    """A step that makes a role needs CREATEROLE unless the role is there."""
    role = f"hive_data_test_role_{uuid.uuid4().hex[:8]}"
    password = uuid.uuid4().hex
    absent = f"hive_data_test_absent_{uuid.uuid4().hex[:8]}"
    present = migrate.Step(98, "has_role", "CREATE ROLE hive_staff NOLOGIN;")
    newer = migrate.Step(99, "makes_role", f"CREATE ROLE {absent} NOLOGIN;")
    creator = f"hive_data_test_creator_{uuid.uuid4().hex[:8]}"
    server = await asyncpg.connect(ADMIN_DSN)
    await server.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
    await server.execute(
        f"CREATE ROLE {creator} LOGIN CREATEROLE PASSWORD '{password}'")
    try:
        async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
            await migrate.apply(dsn)
            admin = await asyncpg.connect(dsn)
            try:
                await admin.execute(
                    f"GRANT USAGE ON SCHEMA {migrate.RECORD_SCHEMA} "
                    f"TO {role}, {creator}; "
                    f"GRANT SELECT ON {migrate.RECORD} TO {role}, {creator}")
            finally:
                await admin.close()
            chosen = migrate.steps() + [present, newer]

            report = await migrate.check(_as(dsn, role, password),
                                         chosen=chosen)
            allowed = await migrate.check(_as(dsn, creator, password),
                                          chosen=chosen)

            assert not report["ok"]
            assert any(f"creates role {absent}" in p
                       for p in report["problems"])
            assert not any("creates role hive_staff" in p
                           for p in report["problems"])
            assert not any("creates role" in p
                           for p in allowed["problems"])
    finally:
        try:
            await server.execute(f"DROP ROLE IF EXISTS {role}")
            await server.execute(f"DROP ROLE IF EXISTS {creator}")
        finally:
            await server.close()


#: The columns the previous release declared, as that release shipped them.
#: Refreshed with the release procedure when a release is tagged (see the
#: README, "Versions"): after that, the steps added since are what this
#: suite proves the release just gone can still live beside.
PREVIOUS = json.loads(
    (Path(__file__).parent / "previous_release_columns.json").read_text())


@pytest.mark.parametrize("version", [s.version for s in migrate.steps()
                                     if s.version > 4])
def test_a_shipped_step_only_adds(version):
    step = next(s for s in migrate.steps() if s.version == version)
    assert migrate.rule_violations(step) == []


@pytest.mark.parametrize("sql, mentions", [
    ("ALTER TABLE core.minds ADD COLUMN x integer NOT NULL;", "NOT NULL"),
    ("ALTER TABLE core.minds ALTER COLUMN owner SET NOT NULL;", "owner"),
    ("ALTER TABLE core.minds DROP COLUMN voice;", "drops a column"),
    ("ALTER TABLE core.minds RENAME COLUMN voice TO sound;", "renames"),
    ("ALTER TABLE core.minds ALTER COLUMN voice TYPE integer;", "retypes"),
    ("DROP TABLE core.minds;", "drops a table"),
    ("DROP SCHEMA core CASCADE;", "drops a schema"),
    ("DROP TYPE core.kind;", "drops a type"),
    ("TRUNCATE core.minds;", "truncates"),
    ("ALTER TABLE core.minds RENAME TO people;", "renames"),
    ("ALTER TABLE core.minds ALTER COLUMN voice SET DATA TYPE integer;",
     "retypes"),
    ("ALTER TABLE core.minds DROP voice;", "drops a column"),
    ("INSERT INTO core.t VALUES ('--x'); DROP TABLE core.minds;",
     "drops a table"),
    ("/* ; */ DROP TABLE core.minds;", "drops a table"),
    ("INSERT INTO core.t VALUES (E'it\\'s'); DROP TABLE core.minds;",
     "drops a table"),
    ('ALTER TABLE "My T" DROP COLUMN "a b";', "drops a column"),
    ("ALTER TABLE core.minds ADD COLUMN a text NOT NULL "
     "CHECK (a <> 'DEFAULT');", "NOT NULL"),
    ("ALTER TABLE core.a ALTER COLUMN x SET DEFAULT 1; "
     "ALTER TABLE core.b ALTER COLUMN x SET NOT NULL;", "NOT NULL"),
])
def test_a_step_that_breaks_the_previous_release_is_named(sql, mentions):
    found = migrate.rule_violations(migrate.Step(99, "bad", sql))
    assert found and any(mentions in line for line in found)


@pytest.mark.parametrize("sql", [
    "ALTER TABLE core.minds ADD COLUMN x integer;",
    "ALTER TABLE core.minds ADD COLUMN x integer NOT NULL DEFAULT 0;",
    "ALTER TABLE core.minds ALTER COLUMN owner SET DEFAULT '', "
    "ALTER COLUMN owner SET NOT NULL;",
    "CREATE TABLE core.fresh (x integer NOT NULL);",
    "ALTER TABLE core.minds ADD COLUMN n bigint NOT NULL "
    "GENERATED ALWAYS AS IDENTITY;",
    "ALTER TABLE core.minds ADD CONSTRAINT u UNIQUE (voice);",
    "ALTER TABLE core.minds ADD COLUMN c integer CHECK (c > 0) "
    "REFERENCES core.other (id);",
    "INSERT INTO core.t VALUES ('a;b -- c DROP TABLE x');",
    "/* a /* b */ ; DROP TABLE core.minds; */ SELECT 1;",
    "CREATE FUNCTION core.f() RETURNS trigger LANGUAGE plpgsql AS $$ "
    "BEGIN DROP TABLE x; RETURN NEW; END $$;",
])
def test_a_step_that_only_adds_is_not_named(sql):
    assert migrate.rule_violations(migrate.Step(99, "ok", sql)) == []


async def test_the_previous_release_still_verifies_and_writes_against_the_current_steps(
        monkeypatch):
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await migrate.apply(dsn)
        # The previous release, as it declares its columns.
        monkeypatch.setattr(
            schema, "COLUMNS", {t: tuple(c) for t, c in PREVIOUS.items()})
        connection = await asyncpg.connect(dsn)
        try:
            await schema.verify(connection)

            # Every column a later step added to a table the old release
            # writes must be one an insert can leave out. (A table the old
            # release has never heard of is nothing it writes to.)
            theirs = {(schema.schema_of(t), schema.bare(t)): set(c)
                      for t, c in PREVIOUS.items()}
            rows = await connection.fetch(
                "SELECT table_schema, table_name, column_name "
                "FROM information_schema.columns "
                "WHERE is_nullable = 'NO' AND column_default IS NULL "
                "AND is_identity = 'NO' AND is_generated = 'NEVER'")
            unknown = sorted(
                f"{r['table_schema']}.{r['table_name']}.{r['column_name']}"
                for r in rows
                if (r["table_schema"], r["table_name"]) in theirs
                and r["column_name"]
                not in theirs[(r["table_schema"], r["table_name"])])
            assert unknown == []

            # And an old-release write: an insert naming only the columns the
            # previous release knows, into a table later steps changed.
            await connection.execute(
                "INSERT INTO board.work_items "
                "(id, kind, title, \"position\") VALUES "
                "('old-release-row', 'task', 'written by the previous "
                "release', 1)")
            assert await connection.fetchval(
                "SELECT count(*) FROM board.work_items "
                "WHERE id = 'old-release-row'") == 1
        finally:
            await connection.close()


async def test_a_database_that_already_holds_steps_18_and_19_gets_the_key_steps_20_to_22_in_order():
    """This host's database records 18 as role_suggested_tier and 19 as
    agent_in_flight. The key steps must come after them: a step is skipped by
    number, so a key step numbered 18 or 19 would never run there."""
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        every = migrate.steps()
        await migrate.apply(dsn, chosen=[s for s in every if s.version <= 19])
        recorded = (await migrate.check(dsn))["recorded"]
        assert recorded[-2:] == [18, 19]
        names = {s.version: s.name for s in every}
        assert names[18] == "role_suggested_tier" and names[19] == "agent_in_flight"

        out = await migrate.apply(dsn)

        # The key steps run in order after 18 and 19. Step 0028 between
        # them is pull request 501's 0028_stop_outcome.sql, on master and
        # merged into this branch: 27, then 28, then the two access steps
        # closing the list. Nothing else may sit between the key steps
        # and the access steps, in any order.
        applied = out["applied"]
        assert applied[:8] == [20, 21, 22, 23, 24, 25, 26, 27]
        assert applied[8:-4] == [28]
        assert applied[-4:] == [29, 30, 31, 32]
        assert [names[v] for v in applied[-4:]] == [
            "access_grants", "group_roles", "shared_rule_changes",
            "shared_rule_notice"]
        assert names[28] == "stop_outcome"
        report = await migrate.check(dsn)
        assert report["ok"] and report["pending"] == []


async def test_minds_not_yet_moved_to_one_key_are_still_accepted_by_the_memory_store_and_tools_after_steps_20_to_22(
        monkeypatch):
    """This host as it is: fifteen minds, each with its own gateway key in the
    one record and a separate memory-store key and tools key that the record
    does not hold. Applying 20 to 22 must not stop any of them being accepted
    (item 841's control mind keeps working untouched), until a mind is moved."""
    import hive_data
    from hive_data import access, core

    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        every = migrate.steps()
        await migrate.apply(dsn, chosen=[s for s in every if s.version <= 19])
        names = [f"mind{i:02d}" for i in range(15)]
        connection = await asyncpg.connect(dsn)
        try:
            for i, name in enumerate(names):
                await connection.execute(
                    "INSERT INTO core.minds (mind_id, name, gateway_url, model, harness, "
                    "registered_at, last_seen, owner) VALUES ($1, $1, 'http://x:8420', 'm', "
                    "'claude', 1, 1, 'daniel')", name)
                await connection.execute(
                    "INSERT INTO core.credentials (holder, username, role, token_sha, created_at) "
                    "VALUES ($1, 'daniel', 'mind', $2, 1)", name,
                    access.digest(f"gateway-key-{name}"))
                await connection.execute(
                    "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at) "
                    "VALUES ($1, 'daniel', 'mind', $2, 1)", name,
                    access.digest(f"memory-key-{name}"))
                await connection.execute(
                    "INSERT INTO tools.api_tokens (name, token_hash, created_at) VALUES ($1, $2, 1)",
                    name, access.digest(f"tools-key-{name}"))
            await connection.execute(
                "INSERT INTO tools.api_tokens (name, token_hash, created_at) "
                "VALUES ('hitl-approver', $1, 1)", access.digest("approver-key"))
        finally:
            await connection.close()

        out = await migrate.apply(dsn)
        # As above: the key steps after 19, then pull request 501's
        # 0028_stop_outcome.sql, on master and merged into this branch,
        # then the access steps closing the list.
        assert out["applied"][:8] == [20, 21, 22, 23, 24, 25, 26, 27]
        assert out["applied"][8:-4] == [28]
        assert out["applied"][-4:] == [29, 30, 31, 32]

        monkeypatch.setenv(hive_data.config.DSN_VAR, dsn)
        await hive_data.connect()
        try:
            for name in names:
                for key, service in ((f"gateway-key-{name}", ""),
                                     (f"memory-key-{name}", "memory"),
                                     (f"tools-key-{name}", "tools")):
                    found = await access.key_for(key, service=service)
                    assert found is not None and found.holder == name, (name, key)
                # Each old key opens only its own service.
                assert await access.key_for(f"memory-key-{name}", service="tools") is None
                assert await access.key_for(f"tools-key-{name}", service="memory") is None
            assert await access.key_for("approver-key", service="tools") is None

            # Moving one mind (a new key in the record) cuts its old
            # memory-store and tools keys off and no other mind's.
            moved = names[0]
            await core.upsert_credential(
                holder=moved, username="daniel", role="mind",
                token_sha=access.digest("its-one-key"), created_at=2)
            assert (await access.key_for("its-one-key")).holder == moved
            assert await access.key_for(f"memory-key-{moved}", service="memory") is None
            assert await access.key_for(f"tools-key-{moved}", service="tools") is None
            assert (await access.key_for(f"memory-key-{names[1]}", service="memory")).holder == names[1]

            # A mind cut off in the record is refused on its old keys too.
            await core.revoke_credential(names[2], 3.0)
            assert await access.key_for(f"memory-key-{names[2]}", service="memory") is None
            assert await access.key_for(f"tools-key-{names[2]}", service="tools") is None

            # Retirement deletes the old keys and nobody presents them again.
            await core.delete_legacy_keys()
            assert await access.key_for(f"memory-key-{names[3]}", service="memory") is None
            assert (await access.key_for(f"gateway-key-{names[3]}")).holder == names[3]
        finally:
            await hive_data.close(drain_timeout=5.0)


async def _host_with_old_keys_only(dsn, name, owner="daniel"):
    """A mind with a memory-store key and a tools key and no row in the one
    record at all."""
    from hive_data import access

    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(
            "INSERT INTO core.minds (mind_id, name, gateway_url, model, harness, "
            "registered_at, last_seen, owner) VALUES ($1, $1, 'http://x:8420', 'm', "
            "'claude', 1, 1, $2)", name, owner)
        await connection.execute(
            "INSERT INTO memory.credentials (holder, username, role, token_sha, created_at) "
            "VALUES ($1, $2, 'mind', $3, 1)", name, owner, access.digest(f"memory-old-{name}"))
        await connection.execute(
            "INSERT INTO tools.api_tokens (name, token_hash, created_at) VALUES ($1, $2, 1)",
            name, access.digest(f"tools-old-{name}"))
    finally:
        await connection.close()


async def test_a_mind_with_no_row_in_the_record_loses_its_old_keys_when_given_a_key_and_when_deleted(
        monkeypatch):
    """A mind carrying only old memory-store and tools keys (no row in the one
    record) is accepted on them until it is moved. Moving it cuts them off, and
    deleting a mind removes them, so a new mind that takes the name (maybe for
    another owner) is not accepted on the old mind's keys."""
    import hive_data
    from hive_data import access, broker_ops, core

    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        await migrate.apply(dsn)
        await _host_with_old_keys_only(dsn, "norow")
        await _host_with_old_keys_only(dsn, "gone")
        monkeypatch.setenv(hive_data.config.DSN_VAR, dsn)
        await hive_data.connect()
        try:
            # With no row, the old keys do not open anything: the record is
            # what a mind is accepted by, and a row is only copied when owner
            # and name are known; here they are accepted by fallback only for
            # a mind with a live row.
            assert await access.key_for("memory-old-norow", service="memory") is None

            # Moving it (a key given, no row before) cuts the old keys off.
            await core.upsert_credential(
                holder="norow", username="daniel", role="mind",
                token_sha=access.digest("norow-one-key"), created_at=2)
            assert (await access.key_for("norow-one-key")).holder == "norow"
            assert await access.key_for("memory-old-norow", service="memory") is None
            assert await access.key_for("tools-old-norow", service="tools") is None
            connection = await asyncpg.connect(dsn)
            try:
                assert await connection.fetchval(
                    "SELECT revoked_at IS NOT NULL FROM memory.credentials WHERE holder = 'norow'")
                assert await connection.fetchval(
                    "SELECT revoked_at IS NOT NULL FROM tools.api_tokens WHERE name = 'norow'")
            finally:
                await connection.close()

            # A deleted mind's old keys are removed: a new mind that takes the
            # name, for another owner and with a row, is not accepted on them.
            await broker_ops.delete_mind("gone")
            connection = await asyncpg.connect(dsn)
            try:
                assert await connection.fetchval(
                    "SELECT count(*) FROM memory.credentials WHERE holder = 'gone'") == 0
                assert await connection.fetchval(
                    "SELECT count(*) FROM tools.api_tokens WHERE name = 'gone'") == 0
                await connection.execute(
                    "INSERT INTO core.minds (mind_id, name, gateway_url, model, harness, "
                    "registered_at, last_seen, owner) VALUES ('gone2', 'gone', 'http://x:8420', "
                    "'m', 'claude', 1, 1, 'sam')")
            finally:
                await connection.close()
            await core.upsert_credential(
                holder="gone", username="sam", role="mind",
                token_sha=access.digest("gone-new-key"), created_at=3)
            assert (await access.key_for("gone-new-key")).username == "sam"
            assert await access.key_for("memory-old-gone", service="memory") is None
            assert await access.key_for("tools-old-gone", service="tools") is None
        finally:
            await hive_data.close(drain_timeout=5.0)


async def test_a_database_without_step_28_refuses_to_verify_rather_than_start_clean():
    """PR 501 Minor 3: the current operations record a turn stopped on
    request as its own outcome, and the gateway records the stop and wakes
    its watcher from that record. Against a database whose outcome checks
    still allow only 'ended' and 'died' — step 28 not applied — every such
    insert is refused, the stop is never recorded and the watcher is never
    woken. `verify` checks what the checks allow, not just the columns: the
    database refuses at startup, naming the step, instead of starting clean
    and failing at the first stopped turn.

    The baseline now carries the widened checks (PR 501 Major 1), so the
    narrow state is built the way a hive migrated before step 28 was
    released carries it: every step but 28 applied, then both checks
    narrowed back to what step 17 wrote. The test fails without the refusal
    in `verify` and passes with it."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        every = migrate.steps()
        # Not `< 28`: with PR 503's steps above 28 in the tree, a database
        # built from the steps below 28 alone lacks their tables and
        # `verify` refuses with SchemaMismatch before it ever reaches
        # StopOutcomeNarrow. `!= 28` holds before and after 503: it selects
        # the same set while 28 is the last step, and once 29 and 30 exist
        # it applies them too, so the database verifies far enough to refuse
        # on step 28 (PR 501 Minor 1, re-review).
        await migrate.apply(dsn, chosen=[s for s in every if s.version != 28])
        connection = await asyncpg.connect(dsn)
        try:
            # The pre-step-28 state, narrowed back: the checks step 17
            # wrote, unnamed, allowing only 'ended' and 'died'.
            await connection.execute(
                "ALTER TABLE core.session_stops "
                "DROP CONSTRAINT session_stops_outcome_check")
            await connection.execute(
                "ALTER TABLE core.session_stops "
                "ADD CHECK (outcome IN ('ended', 'died'))")
            await connection.execute(
                "ALTER TABLE core.session_wakes "
                "DROP CONSTRAINT session_wakes_outcome_check")
            await connection.execute(
                "ALTER TABLE core.session_wakes "
                "ADD CHECK (outcome IN ('ended', 'died'))")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "step 28" in str(caught.value)
            assert "core.session_stops" in str(caught.value)
            assert "core.session_wakes" in str(caught.value)
        finally:
            await connection.close()

        # The step, applied, drops the narrow checks and puts the widened
        # ones in their place; the database verifies and records a stop.
        await migrate.apply(dsn)
        connection = await asyncpg.connect(dsn)
        try:
            await schema.verify(connection)
            await connection.execute(
                "INSERT INTO core.sessions (id, surface, surface_id, "
                "created_at, last_active) VALUES ('s-28', 'web', 'u-28', 1, 1)")
            await connection.execute(
                "INSERT INTO core.session_stops (session_id, stop_key, "
                "outcome, stopped_at) VALUES ('s-28', 't-28', 'stopped', 1)")
            assert await connection.fetchval(
                "SELECT count(*) FROM core.session_stops "
                "WHERE outcome = 'stopped'") == 1
            # A bogus outcome is still refused: the widening added one value.
            with pytest.raises(asyncpg.PostgresError):
                await connection.execute(
                    "INSERT INTO core.session_stops (session_id, stop_key, "
                    "outcome, stopped_at) VALUES ('s-28', 't-29', 'exploded', 1)")
        finally:
            await connection.close()


async def test_a_database_stopped_before_step_28_is_told_which_step_makes_each_absent_table_and_to_run_migrate_apply():
    """PR 503 Minor 1 (Bob, edges): on a real hive stopped before step 28
    the refusal at startup is the missing-tables one — steps 29 and 30
    follow 28, so no migration path makes the access tables without step
    28, and the missing-tables check runs before the outcome checks and
    wins, so the step 28 refusal never fires there — and that refusal named
    the five absent tables and said nothing of the repair. The refusal must
    say the repair beside the naming, in the step 28 message's own words:
    check, then apply, from the hive-comms container (PR 503 nit, Nagatha).
    Story 1149 then weighed the record against each absent table: every one
    of the five is made by a step this database has not had applied, so the
    refusal names each table with that one cause and the step behind it,
    and the two-cause sentence is no longer needed here. Driven on a real
    step-27 database, applied by the migrator itself as a real pre-28 hive
    carries it; the test fails on the refusal that names the tables without
    the command, or without the per-table cause, and passes with them."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        every = migrate.steps()
        await migrate.apply(dsn, chosen=[s for s in every if s.version <= 27])
        connection = await asyncpg.connect(dsn)
        try:
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    # The five access tables are named, and the repair is said beside them
    # in the step 28 message's own words.
    for table in ("board.mind_groups", "board.mind_group_members",
                  "board.group_access", "board.mind_access",
                  "board.group_roles"):
        assert table in said, f"the refusal does not name {table}: {said}"
    assert "python -m hive_data.migrate check, then apply, from the " \
           "hive-comms container" in said, (
        f"the refusal names the absent tables and does not say the repair "
        f"in the step 28 message's words: {said}")
    # Story 1149: each absent table is named with the one cause that is
    # true for it — its step has not been applied — and the step that makes
    # it. Every one of the five is made by a step this record does not
    # hold, so that is the cause the refusal names for each, said once per
    # step for the tables that step makes.
    assert "Step 29 (access_grants) makes board.group_access, " \
           "board.mind_access, board.mind_group_members and " \
           "board.mind_groups, and this database has not had it applied" \
        in said, (
        f"the refusal does not name the one cause and the step for the "
        f"access tables: {said}")
    assert "Step 30 (group_roles) makes board.group_roles, and this " \
           "database has not had it applied" in said, (
        f"the refusal does not name the one cause and the step for "
        f"board.group_roles: {said}")


async def test_a_table_dropped_after_its_step_was_recorded_is_told_to_check_for_a_backup_or_re_run_the_step():
    """Story 1149: on a real fully migrated database with board.mind_access
    dropped by hand, the refusal weighs the migration record against the
    absent table and names the one cause that is true for it: step 29 is
    recorded as applied, so the table was removed after its step ran, and
    apply runs nothing recorded. The repair that cause needs is said beside
    the naming (Daniel, 31 December 2026): check for a backup taken before
    the removal — a database dump or a volume snapshot — if the contents
    mattered, otherwise re-run the step that creates it. Driven on a real
    database; the test fails on the refusal that names both causes without
    weighing the record, and passes with the weighed one."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        await migrate.apply(dsn)
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("DROP TABLE board.mind_access")
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    # The one true cause for the table, and the step behind it.
    assert "The record has step 29 (access_grants) applied, and " \
           "board.mind_access is gone, so it was removed after its step " \
           "ran" in said, (
        f"the refusal does not name the one cause that is true for the "
        f"dropped table: {said}")
    # The repair that cause needs, in the words Daniel decided.
    assert "check for a backup taken before the removal — a database dump " \
           "or a volume snapshot" in said, (
        f"the refusal does not say to check for a backup: {said}")
    assert "re-run the step that creates each of them" in said, (
        f"the refusal does not say to re-run the step: {said}")


async def test_a_table_a_pending_step_makes_is_not_called_removed_because_an_adopted_step_is_recorded():
    """Story 1149, the adoption edge: a database adopted before the record
    existed holds the baseline's tables, and a step recorded as adopted
    made no tables — adoption proves only the tables its baseline wanted,
    and the wanted set leaves out every table a numbered step adds to that
    schema, so the record cannot prove such a table was ever here, even
    when the baseline files this test runs did make it. Drop
    core.session_stops from such a database, with step 17 still pending,
    and the one cause the record supports is the pending step: the refusal
    names step 17 and says this database has not had it applied, not that
    the table was removed, because no recorded step ever made it and the
    weighing will not name a removal the record cannot prove. Driven on a
    real adopted database; the test fails on a weighing that calls any
    recorded step proof the table was here, and passes on the weighed
    one."""
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            for path in (SCHEMA_SQL, MEMORY_SCHEMA_SQL, TOOLS_SCHEMA_SQL,
                         BOARD_SCHEMA_SQL):
                await connection.execute(path.read_text())
        finally:
            await connection.close()
        every = migrate.steps()
        # Every step but 17, as a run that stopped at step 17 would leave
        # the record: the baselines adopted, everything else applied, and
        # step 17 — which makes session_stops with the baseline — still
        # pending. (17's own tables are already in the baseline files, so
        # omitting it from the run leaves nothing else unable to run.)
        await migrate.apply(dsn,
                            chosen=[s for s in every if s.version != 17])
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("DROP TABLE core.session_stops")
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    assert "Step 17 (session_watches) makes core.session_stops" in said, (
        f"the refusal does not name the pending step that makes the table: "
        f"{said}")
    assert "and this database has not had it applied" in said, (
        f"the refusal does not say the step has not been applied: {said}")


async def test_a_dropped_table_with_a_pending_step_makes_is_told_apply_brings_it_back_empty():
    """Story 1149, the interrupted-upgrade edge: a database whose baseline
    ran — recorded 'ran', not adopted — and whose record stops at step 10,
    so every numbered step after it is still pending. A table both a
    baseline and a pending numbered step make (core.session_stops, by
    steps 1 and 17) was made when the baseline ran, so it being gone is
    still a removal after its step was recorded — but apply runs the
    pending step, which makes the table with CREATE TABLE IF NOT EXISTS, so
    the refusal must not claim apply cannot bring it back. It says apply
    brings the table back empty and names the pending step, with the
    backup check beside it if the contents mattered. Driven on a real
    database recorded through step 10; the test fails on the refusal that
    says apply will not bring a removed table back in this state, and
    passes with the weighed one."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        every = migrate.steps()
        await migrate.apply(dsn,
                            chosen=[s for s in every if s.version <= 10])
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("DROP TABLE core.session_stops")
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    # The cause: the baseline ran and made the table, so it was removed
    # after its step ran — and the step that ran is named.
    assert "The record has step 1 (core) applied, and core.session_stops " \
           "is gone, so it was removed after its step ran" in said, (
        f"the refusal does not name the one cause that is true for the "
        f"dropped table: {said}")
    # The repair that is true in this state: apply runs the pending step,
    # so it brings the table back empty — not the claim that it cannot.
    assert "Apply will bring core.session_stops back empty, because step " \
           "17 (session_watches) is still pending and makes it" in said, (
        f"the refusal does not tell the operator apply brings the table "
        f"back: {said}")
    assert "check for a backup taken before the removal — a database dump " \
           "or a volume snapshot" in said, (
        f"the refusal does not say to check for a backup: {said}")


async def test_a_table_removed_after_an_adopted_step_is_told_apply_runs_nothing_the_record_holds():
    """Story 1149, the adopted drop: a database adopted before the record
    existed holds its baseline's tables, and a step recorded as adopted was
    recorded without running. A table that adoption held — one no numbered
    step adds to the schema — and that is now gone was removed after the
    record was made, and the sentence must not say its step ran, because
    it did not. The repair said beside it is the one true for a removed
    table with no pending maker: apply runs nothing the record already
    holds, so a backup taken before the removal if the contents mattered,
    otherwise re-running the step that makes it. Driven on a real adopted
    database; the test fails on the refusal that says the adopted step
    ran, and passes with the weighed one."""
    async with claimed_database(ADMIN_DSN, "hive_data_other_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            for path in (SCHEMA_SQL, MEMORY_SCHEMA_SQL, TOOLS_SCHEMA_SQL,
                         BOARD_SCHEMA_SQL):
                await connection.execute(path.read_text())
        finally:
            await connection.close()
        await migrate.apply(dsn)
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("DROP TABLE board.design_notices")
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    # The cause: the step was recorded as adopted, not run, and the table
    # was removed after the record was made.
    assert "Step 4 (board) is recorded as adopted, and " \
           "board.design_notices is gone, so it was removed after the " \
           "record was made" in said, (
        f"the refusal does not name the one cause that is true for the "
        f"adopted drop: {said}")
    # The repair true for a removed table with no pending maker, naming
    # the table it is about (PR 510 minor, Nagatha: a sentence naming no
    # table reads against a table apply brings back).
    assert "Apply will not bring board.design_notices back, because " \
           "apply runs nothing the record already holds" in said, (
        f"the refusal does not name the table apply cannot bring back: "
        f"{said}")
    assert "check for a backup taken before the removal — a database dump " \
           "or a volume snapshot" in said, (
        f"the refusal does not say to check for a backup: {said}")


async def test_a_table_two_steps_made_is_told_by_the_latest_step_that_ran():
    """Story 1149: core.session_stops is made by the core baseline and by
    step 17, written to run whether or not the baseline did. On a fully
    migrated database both steps ran and the table is gone, so it was
    removed after its step ran — and the step the refusal names is the
    latest that ran, step 17, not the baseline: it is the step written to
    run twice, the one safe to re-run (PR 510 minor, Nagatha: no test
    checked the naming). Driven on a real fully migrated database; the
    test fails on a weighing that names the earliest step that ran, and
    passes on the latest."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        await migrate.apply(dsn)
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("DROP TABLE core.session_stops")
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    # The latest step that ran is the one named behind the cause.
    assert "The record has step 17 (session_watches) applied, and " \
           "core.session_stops is gone, so it was removed after its " \
           "step ran" in said, (
        f"the refusal does not name the latest step that ran as the one "
        f"behind the cause: {said}")


async def test_two_dropped_tables_needing_different_repairs_are_each_named_by_their_own():
    """Story 1149, the mixed drop (PR 510 minor, Nagatha): a database
    recorded through step 10, with core.session_stops and
    core.auth_settings dropped by hand. session_stops is made by the
    baseline that ran and by step 17 still pending, so apply brings it
    back empty; auth_settings is made by the baseline alone, so apply
    runs nothing the record holds and the repair is the backup check or
    the re-run. The shared sentence must name the tables it is about:
    saying "a removed table" names neither, and reads against the line
    before it, which says apply brings one of the two back. Driven on a
    real database recorded through step 10; the test fails on the shared
    sentence that names no table, and passes with each set named."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        every = migrate.steps()
        await migrate.apply(dsn,
                            chosen=[s for s in every if s.version <= 10])
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute("DROP TABLE core.session_stops")
            await connection.execute("DROP TABLE core.auth_settings")
            with pytest.raises(SchemaMismatch) as caught:
                await schema.verify(connection)
        finally:
            await connection.close()
    said = str(caught.value)
    # The table apply brings back is named in that sentence...
    assert "Apply will bring core.session_stops back empty, because step " \
           "17 (session_watches) is still pending and makes it" in said, (
        f"the refusal does not say apply brings session_stops back: "
        f"{said}")
    # ...and the table apply cannot bring back is named in the sentence
    # that says apply cannot — each sentence about its own tables.
    assert "Apply will not bring core.auth_settings back, because apply " \
           "runs nothing the record already holds" in said, (
        f"the refusal does not name the table apply cannot bring back: "
        f"{said}")
    assert "If the contents of core.auth_settings mattered, check for a " \
           "backup taken before the removal" in said, (
        f"the repair sentence does not name the table it is about: "
        f"{said}")


class _RacingConnection:
    """A real connection with a concurrent `migrate apply` run on a second
    connection the moment the missing-tables read returns.

    The wrapper stands in for the database's own timing — which moment an
    apply commits between verify's reads is the one thing a single
    connection cannot arrange — and passes every statement through to the
    connection it wraps unchanged. The code under test is the real verify
    and the real weighing, called on the real database."""

    def __init__(self, connection, dsn: str) -> None:
        self._connection = connection
        self._dsn = dsn
        self._applied = False

    async def fetch(self, query, *args):
        rows = await self._connection.fetch(query, *args)
        await self._race(query)
        return rows

    async def fetchval(self, query, *args):
        value = await self._connection.fetchval(query, *args)
        await self._race(query)
        return value

    async def _race(self, query: str) -> None:
        if not self._applied and "information_schema.columns" in query:
            self._applied = True
            await migrate.apply(self._dsn)

    def __getattr__(self, name):
        return getattr(self._connection, name)


async def test_a_table_a_concurrent_apply_made_is_not_named_removed():
    """Story 1149, the snapshot edge (PR 510 minor, Nagatha): verify reads
    the tables the database does not have, then the migration record —
    separate reads — and an apply that commits between the two would get
    the table it just made named as removed: the record now holds the step
    that ran and made it, and nothing was removed. The weighing reads the
    record and re-checks the tables in one snapshot and keys only the
    names still absent, so a table the apply made is named in no cause and
    the refusal does not fire on it. Driven on a real step-27 database
    with a real apply run on a second connection the moment the
    missing-tables read returns; the test fails on a weighing that trusts
    the list it was given — which names the five access tables as removed
    — and passes with the re-check."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        every = migrate.steps()
        await migrate.apply(dsn, chosen=[s for s in every if s.version <= 27])
        connection = await asyncpg.connect(dsn)
        try:
            await schema.verify(_RacingConnection(connection, dsn))
        finally:
            await connection.close()


async def test_verify_runs_to_completion_on_a_fully_migrated_database():
    """PR 501 Critical 1: `verify` collected the narrow outcome tables in a
    sorted generator expression whose condition held the probe's await, and
    an await inside a generator expression makes the generator an async
    generator — which `sorted` cannot iterate — so verify raised TypeError
    before any check was weighed, on every database, a fully migrated one
    included, and every process that verifies its schema at pool open
    refused to start. A database every step has migrated verifies to
    completion. The test fails on the generator expression and passes on
    the plain loop that replaced it."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        await migrate.apply(dsn)
        connection = await asyncpg.connect(dsn)
        try:
            assert await schema.verify(connection) is None
        finally:
            await connection.close()


async def test_the_outcome_check_weighs_only_the_checks_on_the_outcome_column():
    """PR 501 Nit 3: a substring match over every check on the table passed
    a narrow outcome check beside another check that merely mentioned the
    word, and refused a table carrying no outcome check at all — which
    allows everything, 'stopped' included. Only the checks on the outcome
    column itself decide the refusal."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            # A narrow outcome check beside a check on another column that
            # mentions the word: the refusal stands.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT "
                "session_stops_outcome_check")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT "
                "narrow_outcome CHECK (outcome IN ('ended', 'died'))")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT "
                "mentions_stopped CHECK (stop_key <> 'stopped')")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "core.session_stops" in str(caught.value)

            # A table with no outcome check at all: nothing refuses a
            # 'stopped' insert, and verify passes it.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT narrow_outcome")
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT mentions_stopped")
            await schema.verify(connection)
        finally:
            await connection.close()


async def test_the_outcome_check_is_weighed_by_the_database_itself():
    """PR 501 Nit 2 of the re-review: the pattern judgement passed checks
    that refuse 'stopped' — the NOT of IS NOT DISTINCT FROM read as a
    negation of the clause, and a clause with no values taken as allowing
    everything. The database is asked instead: each check's own
    expression, evaluated with outcome set to 'stopped'. The shapes the
    pattern judgement passed are refused here, and a check weighing
    columns beside the outcome — which a probe holding the outcome column
    alone cannot weigh — falls back to the pattern judgement, which still
    refuses the narrow one and lets the permissive one stand."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            # The shapes the pattern judgement passed: the database weighs
            # each against outcome = 'stopped', refuses it, and verify
            # refuses the table.
            for shape in (
                "CHECK ((outcome IS NOT DISTINCT FROM 'ended'::text))",
                "CHECK ((length(outcome) < 5))",
            ):
                # IF EXISTS: only the first pass finds the schema's own
                # outcome check — the second pass drops the constraint the
                # previous iteration already removed, and an unconditional
                # drop raised UndefinedObjectError there, so the second
                # shape and everything after it never ran (PR 501 Major 1).
                await connection.execute(
                    "ALTER TABLE core.session_stops DROP CONSTRAINT IF EXISTS "
                    "session_stops_outcome_check")
                await connection.execute(
                    f"ALTER TABLE core.session_stops "
                    f"ADD CONSTRAINT hand_written {shape}")
                with pytest.raises(StopOutcomeNarrow) as caught:
                    await schema.verify(connection)
                assert "core.session_stops" in str(caught.value)
                await connection.execute(
                    "ALTER TABLE core.session_stops DROP CONSTRAINT "
                    "hand_written")
            # The table now carries no outcome check of its own. A check
            # weighing a column beside the outcome: the probe cannot weigh
            # it, the pattern judgement does, and it refuses the narrow
            # one — as it always did.
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (outcome IN ('ended', 'died') "
                "AND length(stop_key) > 0)")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "core.session_stops" in str(caught.value)
            # A narrow check naming a second column (PR 501 Nit 5): the
            # probe cannot weigh it, and the fallback refuses it — the NOT
            # of IS NOT DISTINCT FROM is the operator's own and negates
            # nothing; read as a negation of the clause it let this pass.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (outcome IS NOT DISTINCT FROM 'ended' "
                "AND stop_key IS NOT NULL)")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "core.session_stops" in str(caught.value)
            # The permissive shape beside the same unweighable column: the
            # pattern judgement allows it, and verify passes the table.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (outcome <> 'ended' "
                "AND length(stop_key) > 0)")
            await schema.verify(connection)
            # An expression weighing NULL for 'stopped' — an OR with a null
            # term: a CHECK refuses only FALSE, so the row is accepted and
            # the check is not narrow. The database's answer is "allows",
            # read as such and not as a refusal (PR 501 Nit 2, the edges
            # pass).
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK ((outcome = 'ended'::text) OR NULL)")
            await schema.verify(connection)
            # A permissive check added NOT VALID (PR 501 Nit 7): the
            # definition carries the trailing attribute, and without the
            # strip the probe's own SQL would be a syntax error — a
            # permissive check refused at startup, which removing the strip
            # left every test passing before this block.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (outcome IN ('ended', 'died', 'stopped')) NOT VALID")
            await schema.verify(connection)
            # The database allows where the pattern judgement refuses
            # (PR 501 Nit 7): the database's answer is the answer in both
            # directions, so a check it weighs to allowing 'stopped' is
            # allowed even though the pattern scan reads the second clause
            # — a tautology holding no values among them — as an exclusion.
            # Without this shape, a composition that ANDed the database's
            # answer with the pattern's would pass every test.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK ((outcome IS NOT NULL) AND ('ended' = 'ended'))")
            await schema.verify(connection)
        finally:
            await connection.close()


async def test_a_second_column_check_added_not_valid_is_weighed_for_what_it_allows():
    """PR 501 Minor 6: the fallback was handed the definition with its
    trailing constraint attributes still on it — `pg_get_constraintdef`'s
    raw text — and the clause scan read the NOT of a trailing NOT VALID as
    a negation of the clause it landed in. Both directions were seen on a
    real database: a narrow second-column check added NOT VALID passed
    verify although the database refused every stopped insert with it, and
    a wide one was refused startup naming step 28 although it allowed
    'stopped'. Only a hand-written constraint naming a second column,
    added NOT VALID, reaches the fallback with an attribute on it — nothing
    the hive's migrations write does. The test fails without the strip at
    the fallback's call and passes with it."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            # The narrow shape Nit 5 refuses, added NOT VALID: the database
            # refuses every stopped insert with it, so verify refuses too —
            # the trailing attribute is not a negation of the check.
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (outcome IS NOT DISTINCT FROM 'ended' "
                "AND stop_key IS NOT NULL) NOT VALID")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "core.session_stops" in str(caught.value)
            assert "step 28" in str(caught.value)
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            # The wide shape beside the same column, added NOT VALID: it
            # allows 'stopped', and verify passes the table — the attribute
            # turns neither direction the wrong way.
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (outcome IN ('ended', 'died', 'stopped') "
                "AND stop_key IS NOT NULL) NOT VALID")
            await schema.verify(connection)
        finally:
            await connection.close()


async def _armed_watched_pair(clock: float) -> tuple[str, str]:
    """A mind, two sessions and a watch between them, armed.

    The setup the hive's own stop path needs: a watched session with an
    armed watch owed a wake by its sender. Sessions and the watch are the
    package's own functions, not hand-written rows, because the test below
    drives the hive's real insert.
    """
    mind_id = f"mind-{uuid.uuid4().hex[:8]}"
    await core.upsert_mind(
        mind_id=mind_id, name=f"name-{mind_id}",
        gateway_url="http://127.0.0.1:8426", model="claude-opus-5",
        harness="claude", registered_at=clock, last_seen=clock)
    watched = f"sess-{uuid.uuid4().hex[:10]}"
    sender = f"sess-{uuid.uuid4().hex[:10]}"
    for session_id in (watched, sender):
        await core.create_session(
            id=session_id, surface="telegram", surface_id="1",
            mind_id=mind_id, created_at=clock, last_active=clock,
            conversation_id=f"conv-{uuid.uuid4().hex[:10]}")
    await watches.ask(watched, sender, "task", b"\x00" * 32, now=clock)
    await watches.arm(watched, sender, 0)
    return watched, sender


async def test_a_check_refusing_every_stopped_wake_the_hive_writes_is_refused_naming_step_28(
        monkeypatch, clock):
    """PR 501 Major 2: the pattern scan read a clause on another column as
    allowing a stopped turn even standing alone as one side of an OR, so
    `CHECK (outcome IN ('ended', 'died') OR state = 'claimed')` — which
    the database refuses for every stopped wake the hive writes, the
    insert at watches.py writing outcome 'stopped' and taking the default
    'pending' for state — passed verify: the service started and silently
    never recorded a stopped wake, the failure verify exists to prevent.
    The check is tested against the hive's own insert, not arbitrary
    values: the stopped-wake insert is driven for real, the database
    refuses it with the driver's own sentence, and verify refuses the
    check naming step 28. The test fails without the revert — verify
    passes the check and the wake is lost in silence — and passes with
    it."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            monkeypatch.setenv(hive_data.config.DSN_VAR, dsn)
            await hive_data.connect()
            try:
                watched, sender = await _armed_watched_pair(clock)
                await connection.execute(
                    "ALTER TABLE core.session_wakes ADD CONSTRAINT "
                    "hand_written "
                    "CHECK (outcome IN ('ended', 'died') "
                    "OR state = 'claimed')")
                # The hive's own stopped-wake insert: outcome 'stopped',
                # state taking its default. The database refuses it —
                # every stopped wake the hive writes is refused — and the
                # refusal carries the driver's own sentence naming the
                # constraint.
                with pytest.raises(ValueRefused) as caught:
                    await watches.record_stop(watched, "t1", "stopped",
                                              turn_id=1)
                assert "hand_written" in str(caught.value)
            finally:
                await hive_data.close(drain_timeout=5.0)
            # verify refuses the check the database refuses the hive with.
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "core.session_wakes" in str(caught.value)
            assert "step 28" in str(caught.value)
        finally:
            await connection.close()


async def test_a_not_around_a_clause_naming_both_columns_is_weighed_for_what_it_allows(
        monkeypatch, clock):
    """PR 501 Minor 8: a NOT around a clause naming both the outcome and
    another column was read as allowing and then inverted, refusing
    checks the database allows a stopped insert for. Both shapes the
    re-review named are driven here against the database's own answer:
    the hive's stopped-wake insert lands — the watch is owed its wake —
    and verify passes the table. The test fails without the revert —
    verify refused both shapes, naming step 28 — and passes with it."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            monkeypatch.setenv(hive_data.config.DSN_VAR, dsn)
            await hive_data.connect()
            try:
                watched, sender = await _armed_watched_pair(clock)
                shapes = (
                    ("t1", "NOT (stop_key = 'x' AND outcome = 'stopped') "
                     "AND outcome IN ('ended', 'died', 'stopped')"),
                    ("t2", "NOT (stop_key = 'x' OR outcome <> 'stopped')"),
                )
                for stop_key, check in shapes:
                    await connection.execute(
                        "ALTER TABLE core.session_wakes ADD CONSTRAINT "
                        f"hand_written CHECK ({check})")
                    # The database allows the hive's stopped insert: the
                    # watch is owed its wake.
                    owed = await watches.record_stop(watched, stop_key,
                                                     "stopped", turn_id=1)
                    assert owed == [sender]
                    # verify passes the table: the check allows 'stopped'.
                    await schema.verify(connection)
                    await connection.execute(
                        "ALTER TABLE core.session_wakes DROP CONSTRAINT "
                        "hand_written")
            finally:
                await hive_data.close(drain_timeout=5.0)
        finally:
            await connection.close()


async def test_a_probe_error_refuses_startup_naming_the_check_and_the_step():
    """PR 501 Minor 3: `CHECK ((outcome)::integer > 0)` reached startup as
    the driver's own sentence — invalid input syntax for type integer —
    and nothing in it named the outcome check or step 28; a statement
    timeout on the probe did the same. Startup is still refused, as it is
    for any check that refuses a stopped insert, but the refusal is a
    StopOutcomeNarrow now, carrying the driver's error and naming the
    check and the step."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT "
                "session_stops_outcome_check")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK ((outcome)::integer > 0)")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            message = str(caught.value)
            assert "step 28" in message
            assert "invalid input syntax" in message
        finally:
            await connection.close()


async def test_a_resource_failure_or_recovery_conflict_while_weighing_propagates_rather_than_naming_step_28():
    """PR 501 Minor 7: the conversion labelled every error it had not been
    told to spare as a narrow outcome check — "apply step 28" — and errors
    that say nothing about the check went out wearing that label. A check
    calling a function that raises out of memory (SQLSTATE 53200) refused
    startup with the driver's "out of memory" inside a sentence pointing
    at migration step 28, and a hot standby's recovery-conflict cancel
    (SQLSTATE 40001) did the same: the operator was sent to apply a
    migration for the server's own problem. Resource failures and
    transaction rollbacks propagate as what they are now, beside the
    cancellations and the server-gone classes. The test fails without the
    re-raises — both errors arrive as StopOutcomeNarrow — and passes with
    them, each raised by a real function on a real scratch database."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            await connection.execute(
                "CREATE FUNCTION core.weigh_out_of_memory() "
                "RETURNS boolean LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'out of memory' "
                "USING ERRCODE = '53200'; END $$")
            await connection.execute(
                "CREATE FUNCTION core.weigh_recovery_conflict() "
                "RETURNS boolean LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'canceling statement due to "
                "conflict with recovery' USING ERRCODE = '40001'; "
                "END $$")
            # Out of memory, disk full: the server's own problem, carried
            # in the driver's own sentence, and not a refusal naming a
            # check and a step.
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (core.weigh_out_of_memory() OR outcome = 'ended')")
            with pytest.raises(
                    asyncpg.exceptions.InsufficientResourcesError) as caught:
                await schema.verify(connection)
            assert "out of memory" in str(caught.value)
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            # A hot standby's recovery conflict cancels the probe: a
            # transaction rollback, and not a sentence about the check.
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (core.weigh_recovery_conflict() OR outcome = 'ended')")
            with pytest.raises(
                    asyncpg.exceptions.TransactionRollbackError) as caught:
                await schema.verify(connection)
            assert "recovery" in str(caught.value)
        finally:
            await connection.close()


async def test_a_constant_check_that_refuses_every_row_is_weighed_and_refused():
    """PR 501 Nit 6: a bare `CHECK (false)` passed verify — the pg_depend
    join keeps only checks with a dependency on the outcome column, and a
    constant check has none, so it was never weighed, though it refuses
    every row the table would take, 'stopped' included. A check that
    references no column is weighed like any other now: the probe weighs
    it against 'stopped' and the table is refused. A constant that allows
    everything is not a refusal, and passes. Only a hand-written
    constraint can put either there."""
    async with claimed_database(ADMIN_DSN, "hive_data_test_") as dsn:
        connection = await asyncpg.connect(dsn)
        try:
            await connection.execute(SCHEMA_SQL.read_text())
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (false)")
            with pytest.raises(StopOutcomeNarrow) as caught:
                await schema.verify(connection)
            assert "core.session_stops" in str(caught.value)
            # The mirror: a constant that allows everything refuses
            # nothing, and the table verifies.
            await connection.execute(
                "ALTER TABLE core.session_stops DROP CONSTRAINT hand_written")
            await connection.execute(
                "ALTER TABLE core.session_stops ADD CONSTRAINT hand_written "
                "CHECK (true)")
            await schema.verify(connection)
        finally:
            await connection.close()
