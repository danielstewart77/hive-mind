"""Bring a database to the hive's schema, and say first whether it can be.

    python -m hive_data.migrate check --dsn D    # exit 0, or 2 with problems
    python -m hive_data.migrate apply --dsn D    # exit 0, 2 refused, 1 failed
    ... --board-owner NAME   # whose today's board rows, design sessions,
                             # notices and canvas become (steps 24 and 25)

`--dsn` defaults to `HIVE_DATABASE_URL`. Both print one JSON object on
stdout and, when something is wrong, one line per problem on stderr.

The schema is a numbered list of steps. The four baseline steps are the four
files in `schema/` — `core` (1), `memory` (2), `tools` (3), `board` (4), in
that order because `board.design_sessions` has foreign keys into `core`.
Every later fix is a new file `schema/steps/NNNN_name.sql` with NNNN above 4;
the baseline files are never edited to change a schema that has shipped,
because a hive that already ran them would never see the edit.

Each step runs in one transaction together with the row recording it in
`hive_meta.migrations`, so a step is either applied and recorded or neither.

A database the hive reached before this record existed is *adopted* rather
than re-run: a baseline step whose schema already holds every table this
package declares for it is recorded without running. "Present" means every
declared table, not the schema existing — `schema.verify` lets a database
open with no `memory` schema at all, which is right for comms and wrong for
deciding an install is done. A schema holding some of its tables is neither
present nor absent and is refused: the baseline files are bare `CREATE`s and
cannot complete one, and guessing which objects are missing is how a
migration damages a hive it was asked to finish.

The startup refusal weighs the record the same way: `schema.verify` asks
`absent_table_causes` why each table the package declares and the database
does not have is absent, and the refusal names the one cause that is true
for it, with the repair that cause needs (story 1149).

`check` writes nothing. `apply` runs `check` first and writes nothing when it
reports a problem.

The step rule. The previous release must keep starting against a database
that carries the new steps, because going back a release does not un-migrate
the database and a release starts only if `schema.verify` passes and its own
writes still land. So a step only adds:

* a new table, schema, index, function, trigger or role is fine;
* `ADD COLUMN` is fine when the column is nullable or has a DEFAULT (or is an
  identity): an old release writing a row that does not name it must still
  succeed, so a NOT NULL column with no default is refused;
* `SET NOT NULL` on an existing column is fine only when the same step gives
  that column a default or an identity, for the same reason;
* nothing is dropped, renamed or retyped (`DROP TABLE|COLUMN|SCHEMA|TYPE`,
  `RENAME`, `ALTER COLUMN ... TYPE`), and nothing is truncated: the old
  release names those columns and tables in every read.

`rule_violations(step)` is that rule as code, and the suite runs it over every
step the package ships. It reads the statements; it cannot see a trigger or a
new CHECK or UNIQUE constraint that would refuse an old release's row, so a
step adding one says in its header why the previous release's writes still
pass. A step that has to break the rule is a two-release change: release one
stops using the column, release two removes it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import asyncpg

from .errors import MigrationFailed, MigrationRefused
from .schema import COLUMNS, bare, schema_of

_SCHEMA_DIR = Path(__file__).parent / "schema"
STEPS_DIR = _SCHEMA_DIR / "steps"

#: Where the record lives. Its own schema so that no hive schema has to
#: exist for the record to, and so that `public` — which on Postgres 15 and
#: later a non-owner may not create in — is never written.
RECORD_SCHEMA = "hive_meta"
RECORD = f"{RECORD_SCHEMA}.migrations"

#: One migration at a time per database. Two installers racing would each
#: see a step pending and the second would fail on objects the first made.
_LOCK = "hive_data.migrate"

#: The extensions the memory step creates, and whether a non-superuser may.
#: `vector` is not trusted: only a superuser installs it. `unaccent` is
#: trusted, which needs CREATE on the database instead.
EXTENSIONS: dict[str, bool] = {"vector": False, "unaccent": True}
_MEMORY_VERSION = 2

#: The step that gives every existing board row a person, and the setting it
#: reads the person's name from. The name is never chosen by the step.
_BOARD_OWNER_STEPS = ("board_per_person", "design_per_person")
_BOARD_OWNER_SETTING = "hive.board_owner"
BOARD_OWNER_VAR = "HIVE_BOARD_OWNER"


class _DryRun(Exception):
    """Raised to end a rehearsal inside its transaction, so it rolls back."""


@dataclass(frozen=True)
class Step:
    version: int
    name: str
    sql: str
    #: The hive schema a baseline step creates. Only these can be adopted.
    schema: str | None = None


@dataclass(frozen=True)
class AbsentCause:
    """Why a table the package declares and the database does not have is
    absent, weighed against the record (story 1149).

    `unapplied`: no recorded step ever made the table and a step that would
    is still pending, so `apply` is the repair. `dropped`: a recorded step
    made the table and it is gone, so it was removed after its step was
    recorded and `apply` runs nothing recorded. `unknown`: no step this
    package ships makes the table, so the record weighs nothing against it
    — none of the declared tables is in that case today.
    """

    kind: str
    #: The step behind the cause: for `unapplied`, the earliest creating
    #: step still pending; for `dropped`, the recorded step that made the
    #: table, the one to re-run. `None` for `unknown`.
    version: int | None = None
    name: str | None = None
    #: For `dropped`: how the naming step is recorded, 'ran' or 'adopted'
    #: — an adopted step was recorded without running, and the sentence
    #: must say so truly — and the step that would make the table and is
    #: still pending, if any: `apply` runs it, so it brings the table back
    #: empty. `None` for `unapplied` and `unknown`.
    how: str | None = None
    pending_version: int | None = None
    pending_name: str | None = None


def baseline() -> list[Step]:
    """The four files in `schema/`, as steps 1 to 4."""
    return [
        Step(n, s, (_SCHEMA_DIR / f"{s}.sql").read_text(), schema=s)
        for n, s in ((1, "core"), (_MEMORY_VERSION, "memory"),
                     (3, "tools"), (4, "board"))
    ]


_STEP_FILE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")


def steps(directory: Path | None = None) -> list[Step]:
    """Every step this package ships, in version order."""
    out = baseline()
    folder = STEPS_DIR if directory is None else directory
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.name.startswith("."):
                continue
            match = _STEP_FILE.match(path.name)
            if not match:
                raise ValueError(
                    f"{path.name} is not a step file: name it NNNN_name.sql")
            out.append(Step(int(match[1]), match[2], path.read_text()))
    versions = [s.version for s in out]
    if versions != sorted(set(versions)):
        raise ValueError(f"step versions must be unique and ordered: {versions}")
    return out


def _statements(sql: str) -> list[str]:
    """Top-level statements of a step, for the step rule.

    Comments (`--` and block) are dropped only outside quotes; the inside of a
    single-quoted literal is emptied (a word in a string is not a keyword);
    a double-quoted identifier keeps its text with anything but word
    characters made `_` so it stays one token. A dollar-quoted body (function
    and DO blocks) is kept whole and unread: its statements are not checked,
    which the module docstring says. An unterminated one raises.
    """
    out: list[str] = []
    buffer: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        two = sql[i:i + 2]
        char = sql[i]
        if two == "--":
            i = sql.find("\n", i)
            i = n if i < 0 else i
            continue
        if two == "/*":
            depth, j = 1, i + 2
            while depth:
                nxt = re.search(r"/\*|\*/", sql[j:])
                if not nxt:
                    raise ValueError("unterminated block comment in a step")
                depth += 1 if nxt[0] == "/*" else -1
                j += nxt.end()
            i = j
            buffer.append(" ")
            continue
        if char == "'":
            escaped = i > 0 and sql[i - 1] in "eE" and not (
                i > 1 and (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            j = i + 1
            while True:
                j = sql.find("'", j)
                if j < 0:
                    raise ValueError("unterminated string in a step")
                if escaped and sql[j - 1] == "\\" and (
                        len(sql[:j]) - len(sql[:j].rstrip("\\"))) % 2:
                    j += 1
                    continue
                if sql[j + 1:j + 2] == "'":
                    j += 2
                    continue
                break
            buffer.append("''")
            i = j + 1
            continue
        if char == '"':
            j = sql.find('"', i + 1)
            if j < 0:
                raise ValueError("unterminated quoted identifier in a step")
            buffer.append(re.sub(r"\W", "_", sql[i + 1:j]) or "_")
            i = j + 1
            continue
        if char == "$":
            tag = re.match(r"\$[A-Za-z_]*\$", sql[i:])
            if tag:
                end = sql.find(tag[0], i + len(tag[0]))
                if end < 0:
                    raise ValueError("unterminated dollar-quoted body in a step")
                buffer.append("$$")
                i = end + len(tag[0])
                continue
        if char == ";":
            out.append("".join(buffer).strip())
            buffer = []
        else:
            buffer.append(char)
        i += 1
    out.append("".join(buffer).strip())
    return [t for t in out if t]


def _clauses(alter: str) -> list[str]:
    """The comma-separated actions of one ALTER TABLE, outside brackets."""
    out, depth, start = [], 0, 0
    for index, char in enumerate(alter):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            out.append(alter[start:index])
            start = index + 1
    out.append(alter[start:])
    return [c.strip() for c in out if c.strip()]


_ALTER_TABLE = re.compile(
    r"^ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(\S+)\s+(.*)$",
    re.IGNORECASE | re.DOTALL)
_ADD_COLUMN = re.compile(
    r"^ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"
    r"\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s+(.*)$", re.IGNORECASE | re.DOTALL)
_ADD_OTHER = re.compile(r"^ADD\s+(CONSTRAINT|PRIMARY|UNIQUE|CHECK|FOREIGN|EXCLUDE)\b",
                        re.IGNORECASE)
_ALTER_COLUMN = re.compile(
    r"^ALTER\s+(?:COLUMN\s+)?\"?([A-Za-z_][A-Za-z0-9_]*)\"?\s+(.*)$",
    re.IGNORECASE | re.DOTALL)
_BANNED = (
    (re.compile(r"^DROP\s+(TABLE|SCHEMA|TYPE)\b", re.IGNORECASE),
     "drops a {0}"),
    (re.compile(r"^TRUNCATE\b", re.IGNORECASE), "truncates a table"),
    (re.compile(r"^ALTER\s+(?:TABLE|SCHEMA|INDEX|SEQUENCE|TYPE)\b.*?\bRENAME\b",
                re.IGNORECASE | re.DOTALL), "renames something"),
)


def rule_violations(step: Step) -> list[str]:
    """What in this step would stop the previous release starting or writing.

    Empty when the step only adds (see the module docstring). Reads the
    step's statements, not a database.
    """
    found: list[str] = []
    statements = _statements(step.sql)
    defaulted: set[tuple[str, str]] = set()
    for statement in statements:
        match = _ALTER_TABLE.match(statement)
        if not match:
            continue
        for clause in _clauses(match[2]):
            col = _ALTER_COLUMN.match(clause)
            if col and re.match(r"^(SET\s+DEFAULT|ADD\s+GENERATED)\b",
                                col[2], re.IGNORECASE):
                defaulted.add((match[1].lower(), col[1].lower()))
    for statement in statements:
        for pattern, why in _BANNED:
            hit = pattern.match(statement)
            if hit:
                found.append(why.format(*(g.lower() for g in hit.groups())))
        match = _ALTER_TABLE.match(statement)
        if not match:
            continue
        table = match[1]
        for clause in _clauses(match[2]):
            if re.match(r"^DROP\s+COLUMN\b", clause, re.IGNORECASE) or (
                    re.match(r"^DROP\s+(?!CONSTRAINT\b|NOT\b|DEFAULT\b)\S",
                             clause, re.IGNORECASE)):
                found.append(f"{table}: drops a column ({clause})")
            elif re.match(r"^RENAME\b", clause, re.IGNORECASE):
                found.append(f"{table}: renames something ({clause})")
            add = _ADD_COLUMN.match(clause)
            if add and not _ADD_OTHER.match(clause):
                rest = add[2]
                if (re.search(r"\bNOT\s+NULL\b", rest, re.IGNORECASE)
                        and not re.search(r"\b(DEFAULT|GENERATED)\b", rest,
                                          re.IGNORECASE)):
                    found.append(
                        f"{table}: adds column {add[1]} NOT NULL with no "
                        "default, so the previous release's inserts fail")
                continue
            col = _ALTER_COLUMN.match(clause)
            if col:
                action = col[2]
                if re.match(r"^(SET\s+DATA\s+)?TYPE\b", action, re.IGNORECASE):
                    found.append(f"{table}: retypes column {col[1]}")
                elif (re.match(r"^SET\s+NOT\s+NULL\b", action, re.IGNORECASE)
                        and (table.lower(), col[1].lower()) not in defaulted):
                    found.append(
                        f"{table}: sets {col[1]} NOT NULL without giving it "
                        "a default or identity in the same step")
    return found


_CREATES_TABLE = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)


def _added_by_steps(chosen: list[Step], schema: str) -> set[str]:
    """Tables in `schema` that a numbered step, not its baseline, creates."""
    return {
        table
        for step in chosen if step.schema is None
        for where, table in _CREATES_TABLE.findall(_code(step.sql))
        if where == schema
    }


def _declared(schema: str) -> set[str]:
    return {bare(t) for t in COLUMNS if schema_of(t) == schema}


def _creating_steps(chosen: list[Step]) -> dict[str, list[Step]]:
    """Lower-cased `schema.table` -> the steps whose SQL creates it, in
    version order. A table two steps make (a baseline and a numbered step
    written to run whether or not the baseline did) appears under both."""
    out: dict[str, list[Step]] = {}
    for step in chosen:
        for schema, table in _CREATES_TABLE.findall(_code(step.sql)):
            out.setdefault(f"{schema}.{table}".lower(), []).append(step)
    return out


async def absent_table_causes(connection, absent_tables: list[str]
                              ) -> dict[str, AbsentCause]:
    """Why each absent table is absent, weighed against the record.

    A table this package declares and the database does not have is made by
    one of these steps' SQL, and the record says which of them this database
    has had applied, which is what tells the two causes apart:

    * a step that ran made the table, so a table it made and now missing was
      removed after its step was recorded — `dropped`, and `apply` runs
      nothing recorded, so the repair is beside the refusal's naming. A
      creator still pending is carried beside the cause, because apply runs
      that step and brings this table back empty, and the sentence must not
      claim it does not;
    * a step that was adopted made no tables — adoption records it because
      the schema already held the tables its baseline wanted — so an adopted
      step proves nothing about a table a numbered step adds to its schema.
      Those tables may never have existed here, and a pending step that
      makes them is the cause — `unapplied`;
    * no recorded step made the table and a step that would is pending —
      `unapplied`, and `apply` is the repair.

    Keyed by the names still absent. A table this weighing finds present —
    an apply that committed after the list was read made it — gets no
    cause, because none is true for it and it must not be named in either
    (PR 510 minor, Nagatha): the record and the presence of the tables
    are read as one snapshot, so a table apply made between the two reads
    is present here and is named nowhere. A name no shipped step makes
    gets `unknown`, which the record cannot answer for (none of the
    declared tables is).
    """
    states, present = await _states_and_absent(connection, absent_tables)
    chosen = steps()
    creators = _creating_steps(chosen)
    out: dict[str, AbsentCause] = {}
    for table in absent_tables:
        if table in present:
            continue
        made_by = creators.get(table.lower(), [])
        if not made_by:
            out[table] = AbsentCause("unknown")
            continue
        recorded = [s for s in made_by if s.version in states]
        pending = [s for s in made_by if s.version not in states]
        ran = [s for s in recorded if states[s.version] == "ran"]
        if ran:
            # A step that ran made the table; it is gone now, so it was
            # removed after its step was recorded. The latest step that ran
            # is the one to name: for a table a numbered step makes with
            # IF NOT EXISTS, that is the step safe to run again. A creator
            # still pending is carried beside it: apply runs that step, so
            # for this table apply brings it back empty, and the sentence
            # must not claim it does not.
            maker = pending[0] if pending else None
            out[table] = AbsentCause(
                "dropped", ran[-1].version, ran[-1].name, "ran",
                maker.version if maker else None,
                maker.name if maker else None)
            continue
        adopted = [s for s in recorded
                   if states[s.version] == "adopted"]
        schema = table.split(".", 1)[0]
        if adopted and bare(table) not in _added_by_steps(chosen, schema):
            # The adoption held every table this baseline wanted and no
            # numbered step adds this one, so it was here at adoption and
            # is gone now: removed after the record was made. An adopted
            # step was recorded without running, and the sentence says so.
            maker = pending[0] if pending else None
            out[table] = AbsentCause(
                "dropped", adopted[-1].version, adopted[-1].name,
                "adopted",
                maker.version if maker else None,
                maker.name if maker else None)
            continue
        if pending:
            out[table] = AbsentCause("unapplied", pending[0].version,
                                     pending[0].name)
        else:
            out[table] = AbsentCause("unknown")
    return out


async def _recorded(connection) -> dict[int, str]:
    exists = await connection.fetchval(
        "SELECT to_regclass($1) IS NOT NULL", RECORD)
    if not exists:
        return {}
    rows = await connection.fetch(f"SELECT version, name FROM {RECORD}")
    return {r["version"]: r["name"] for r in rows}


#: The presence of the listed tables, as one statement.
_PRESENCE_SQL = (
    "SELECT t AS table_name, to_regclass(t) IS NOT NULL AS present "
    "FROM unnest($1::text[]) AS t")

#: The record and the presence of the listed tables, as one statement, so
#: the two answers are one snapshot. The record's table is named in the
#: SQL only once its existence has been checked: SQL cannot name a table
#: that may not exist.
_RECORD_AND_PRESENCE_SQL = (
    "SELECT (SELECT jsonb_object_agg(version::text, how) "
    "FROM {record}) AS states, "
    "t AS table_name, to_regclass(t) IS NOT NULL AS present "
    "FROM unnest($1::text[]) AS t")


async def _states_and_absent(connection, absent_tables: list[str]
                             ) -> tuple[dict[int, str], set[str]]:
    """The record (version -> 'ran' or 'adopted') and which of
    `absent_tables` are still absent, read as one snapshot.

    The two answers have to be one snapshot (PR 510 minor, Nagatha): a
    table the missing-tables read found absent and an `apply` makes before
    the record is read would otherwise be weighed against a record that
    now holds the step that made it, and named as removed — the step ran
    and made the table, and nothing was removed. One statement reads the
    record and the presence of the tables together, so the two answer for
    the same moment; a table present in that snapshot is not absent and
    gets no cause.

    With no record, nothing has been applied, and the presence read alone
    is still the same-moment answer for the tables.
    """
    exists = await connection.fetchval(
        "SELECT to_regclass($1) IS NOT NULL", RECORD)
    if not exists:
        rows = await connection.fetch(_PRESENCE_SQL, absent_tables)
        return {}, {r["table_name"] for r in rows if r["present"]}
    rows = await connection.fetch(
        _RECORD_AND_PRESENCE_SQL.format(record=RECORD), absent_tables)
    raw = rows[0]["states"] if rows else None
    states: dict[int, str] = {}
    if raw:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        states = {int(k): v for k, v in parsed.items()}
    present = {r["table_name"] for r in rows if r["present"]}
    return states, present


async def _tables(connection, schema: str) -> set[str] | None:
    """The tables a schema holds, or None when the schema does not exist.

    Read from `pg_catalog`, not `information_schema`, which shows a role
    only the tables it holds a privilege on.
    """
    if not await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = $1)",
            schema):
        return None
    rows = await connection.fetch(
        "SELECT c.relname FROM pg_class c JOIN pg_namespace n "
        "ON n.oid = c.relnamespace WHERE n.nspname = $1 "
        "AND c.relkind IN ('r', 'p')", schema)
    return {r["relname"] for r in rows}


async def _plan(connection, chosen: list[Step]) -> dict[str, Any]:
    """What `apply` would do, and every reason it cannot. Reads only."""
    problems: list[str] = []
    recorded = await _recorded(connection)
    known = {s.version for s in chosen}
    for version in sorted(set(recorded) - known):
        problems.append(
            f"the database records step {version} ({recorded[version]}), "
            "which this hive_data does not know: it was migrated by a newer "
            "one. Upgrade hive_data rather than run an older schema on it")

    adopt: list[Step] = []
    run: list[Step] = []
    for step in chosen:
        if step.version in recorded:
            continue
        if step.schema is not None:
            have = await _tables(connection, step.schema)
            # A table a numbered step adds to a baseline schema is not part
            # of that baseline: a database applied before the record existed
            # predates it, is still the whole baseline, and gets the table
            # when the step that adds it runs.
            wanted = _declared(step.schema) - _added_by_steps(
                chosen, step.schema)
            if have is not None and wanted <= have:
                adopt.append(step)
                continue
            if have and have & wanted:
                problems.append(
                    f"the {step.schema} schema is partly there: it lacks "
                    + ", ".join(sorted(f"{step.schema}.{t}"
                                       for t in wanted - have))
                    + ". A partial schema is not completed automatically; "
                    "restore it or drop it so the step can create it whole")
                continue
        run.append(step)

    privileges = await connection.fetchrow(
        "SELECT r.rolsuper AS superuser, r.rolcreaterole AS createrole, "
        "has_database_privilege(current_database(), 'CREATE') AS db_create, "
        "current_user AS role, current_database() AS db "
        "FROM pg_roles r WHERE r.rolname = current_user")
    creates_schema = bool(adopt or run) and not await connection.fetchval(
        "SELECT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = $1)",
        RECORD_SCHEMA)
    creates_schema = creates_schema or any(
        s.schema or _CREATES_SCHEMA.search(_code(s.sql)) for s in run)
    if creates_schema and not privileges["db_create"]:
        problems.append(
            f"role {privileges['role']} has no CREATE on database "
            f"{privileges['db']}, and the schema needs it to create its "
            f"schemas. Run: GRANT CREATE ON DATABASE \"{privileges['db']}\" "
            f"TO \"{privileges['role']}\"")

    problems.extend(await _reference_problems(connection, run, privileges))
    problems.extend(await _role_problems(connection, run, privileges))

    if any(s.version == _MEMORY_VERSION for s in run):
        problems.extend(await _extension_problems(connection, privileges))

    return {"problems": problems, "recorded": sorted(recorded),
            "adopt": adopt, "run": run}


#: A later step that makes a schema of its own (step 6 makes `staff`) needs
#: CREATE on the database just as a baseline step does. Only the baseline
#: steps declare the schema they make, so the later ones are read for it.
_CREATES_SCHEMA = re.compile(r"\bCREATE\s+SCHEMA\b", re.IGNORECASE)

#: A foreign key into a table that already exists needs the REFERENCES
#: privilege on it, which a role that owns its own schema does not get on
#: someone else's (`core.sessions` is the usual target).
_REFERENCES = re.compile(
    r"\bREFERENCES\s+([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE)


#: A step that makes a role (step 7 makes `hive_staff`) needs CREATEROLE,
#: unless the role is already there and the step only grants to it.
_CREATES_ROLE = re.compile(
    r"\bCREATE\s+ROLE\s+([A-Za-z_][A-Za-z0-9_]*)", re.IGNORECASE)


async def _role_problems(connection, run: list[Step],
                         privileges) -> list[str]:
    if privileges["superuser"] or privileges["createrole"]:
        return []
    out: list[str] = []
    for step in run:
        for name in _CREATES_ROLE.findall(_code(step.sql)):
            if await connection.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM pg_roles "
                    "WHERE rolname = $1)", name.lower()):
                continue
            out.append(
                f"step {step.version} ({step.name}) creates role "
                f"{name.lower()}, and role {privileges['role']} may not "
                f"create roles. Run as a superuser: CREATE ROLE "
                f"{name.lower()} NOLOGIN")
    return out


def _code(sql: str) -> str:
    """A step's SQL without its `--` comments, which name things freely."""
    return re.sub(r"--[^\n]*", "", sql)


async def _reference_problems(connection, run: list[Step],
                              privileges) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for step in run:
        for schema, table in _REFERENCES.findall(_code(step.sql)):
            target = f"{schema}.{table}".lower()
            if target in seen:
                continue
            seen.add(target)
            # A table not there yet is one these steps create, as this role.
            # Looked up in `pg_catalog` by name rather than `to_regclass`,
            # which raises for a role with no USAGE on the schema.
            row = await connection.fetchrow(
                "SELECT c.oid, has_table_privilege(c.oid, 'REFERENCES') "
                "AS refs, has_schema_privilege(n.oid, 'USAGE') AS usage "
                "FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace "
                "WHERE lower(n.nspname) = $1 AND lower(c.relname) = $2",
                schema.lower(), table.lower())
            if row is None:
                continue
            role = privileges["role"]
            lacks, grants = [], []
            if not row["usage"]:
                lacks.append(f"USAGE on schema {schema.lower()}")
                grants.append(f'GRANT USAGE ON SCHEMA {schema.lower()} '
                              f'TO "{role}"')
            if not row["refs"]:
                lacks.append(f"REFERENCES on {target}")
                grants.append(f'GRANT REFERENCES ON {target} TO "{role}"')
            if lacks:
                out.append(
                    f"step {step.version} ({step.name}) has a foreign key "
                    f"into {target}, and role {role} lacks "
                    + " and ".join(lacks) + ". Run: " + "; ".join(grants))
    return out


async def _extension_problems(connection, privileges) -> list[str]:
    out: list[str] = []
    public_create = await connection.fetchval(
        "SELECT CASE WHEN EXISTS (SELECT 1 FROM pg_namespace "
        "WHERE nspname = 'public') "
        "THEN has_schema_privilege('public', 'CREATE') END")
    for name, trusted in EXTENSIONS.items():
        row = await connection.fetchrow(
            "SELECT e.extnamespace::regnamespace::text AS schema "
            "FROM pg_extension e WHERE e.extname = $1", name)
        if row is not None:
            if row["schema"] != "public":
                out.append(
                    f"extension {name} is installed in schema "
                    f"{row['schema']}; the memory schema expects it in "
                    f"public. Run: ALTER EXTENSION {name} SET SCHEMA public")
            continue
        available = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_available_extensions "
            "WHERE name = $1)", name)
        if not available:
            package = "pgvector" if name == "vector" else "postgresql-contrib"
            out.append(
                f"extension {name} is not available on this server: install "
                f"{package} on the Postgres host (or use an image that has "
                "it, such as pgvector/pgvector)")
            continue
        if not privileges["superuser"]:
            if not trusted:
                out.append(
                    f"extension {name} is not installed and role "
                    f"{privileges['role']} may not add it: {name} is not a "
                    "trusted extension, so a superuser must run "
                    f"CREATE EXTENSION {name} WITH SCHEMA public on database "
                    f"{privileges['db']} first")
                continue
            if not privileges["db_create"]:
                out.append(
                    f"extension {name} is not installed and role "
                    f"{privileges['role']} may not add it without CREATE on "
                    f"database {privileges['db']}")
                continue
        if public_create is None:
            out.append(f"extension {name} goes in schema public, which "
                       "this database does not have")
        elif not public_create:
            out.append(
                f"extension {name} is not installed and role "
                f"{privileges['role']} has no CREATE on schema public, where "
                f"it goes. Run: GRANT CREATE ON SCHEMA public TO "
                f"\"{privileges['role']}\" (or create the extension as its "
                "owner)")
    return out


async def _rehearse(connection, step: Step, board_owner: str | None
                    ) -> tuple[list[str], list[str]]:
    """Run one step in a transaction that is always rolled back.

    Returns what the step said (its notices) and why it would refuse (the
    problems). Used for the step that gives the board's rows an owner, so that
    whoever runs `check` or `apply` is told whose board the rows are about to
    become before anything is written. A hive that has no board yet has
    nothing to rehearse.

    The rehearsal runs the step's `ALTER TABLE` and so briefly takes the
    strongest lock on `board.work_items` (waiting at most the step's own ten
    seconds for it) before the rollback. If the database refuses that (lock
    not got, read-only or unprivileged role) the answer is a problem saying the
    rehearsal could not run, never a "would refuse".
    """
    present = await connection.fetchval(
        "SELECT to_regclass('board.work_items') IS NOT NULL "
        "AND to_regclass('board.design_sessions') IS NOT NULL "
        "AND to_regclass('core.users') IS NOT NULL")
    if not present:
        return [], []
    notices: list[str] = []

    def listen(_connection, message) -> None:
        notices.append(str(getattr(message, "message", message)))

    connection.add_log_listener(listen)
    try:
        try:
            async with connection.transaction():
                await connection.execute(
                    "SELECT set_config($1, $2, false)",
                    _BOARD_OWNER_SETTING, board_owner or "")
                await connection.execute(step.sql)
                raise _DryRun
        except _DryRun:
            pass
    except asyncpg.RaiseError as error:
        # The step's own refusal: it said no about whose board the rows become.
        return [], [f"step {step.version} ({step.name}) would refuse: "
                    f"{getattr(error, 'message', None) or error}"]
    except asyncpg.PostgresError as error:
        # The database said no before the step could answer. The check cannot
        # do the one thing it is run for, so it says not ok.
        return [], [_could_not_rehearse(step, error)]
    finally:
        connection.remove_log_listener(listen)
    return notices, []


def _could_not_rehearse(step: Step, error: Exception) -> str:
    """A problem saying what could not be rehearsed, why, and what to do."""
    what = f"step {step.version} ({step.name}) could not be rehearsed"
    why = getattr(error, "message", None) or str(error)
    if isinstance(error, asyncpg.LockNotAvailableError):
        return (f"{what}: the table is locked by another session ({why}). "
                "Nothing was checked, including the owner name. Wait until "
                "the console and the gateway are quiet, then run check again.")
    if isinstance(error, (asyncpg.InsufficientPrivilegeError,
                                asyncpg.ReadOnlySQLTransactionError)):
        return (f"{what}: this database account may not alter the table "
                f"({why}). Nothing was checked, including the owner name, "
                "and apply would be refused. Run check with the account "
                "that owns the hive's tables.")
    return (f"{what}: {why}. Nothing was checked, including the owner name. "
            "Fix that and run check again.")


def _report(plan: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": not plan["problems"],
        "problems": plan["problems"],
        "notices": plan.get("notices", []),
        "recorded": plan["recorded"],
        "adopt": [s.version for s in plan["adopt"]],
        "pending": [{"version": s.version, "name": s.name}
                    for s in plan["run"]],
    }


async def _board_owner_preview(connection, plan: dict[str, Any],
                               board_owner: str | None) -> None:
    plan["notices"] = []
    for step in plan["run"]:
        if step.name in _BOARD_OWNER_STEPS:
            notices, problems = await _rehearse(connection, step, board_owner)
            plan["notices"] = [*plan["notices"], *notices]
            plan["problems"] = [*plan["problems"], *problems]


#: What a step gives an owner to: the step, and the table and the words that
#: name its rows. A row an older release writes after the step has no owner.
_OWNED_ROWS = (
    ("board_per_person", "board.work_items", "board rows"),
    ("design_per_person", "board.design_sessions", "design sessions"),
    ("design_per_person", "board.design_notices", "design notices"),
)


async def _ownerless_rows(connection, pending: list[Step]) -> list[str]:
    """Name, with counts, the rows that belong to nobody.

    An older release still running during a rollout writes rows without an
    owner, and such a row is on nobody's list. The step has already run and
    will not run again, so this is the only place anyone is told. A step that
    is still to run is left out: it is about to give its rows an owner.
    """
    waiting = {step.name for step in pending}
    said: list[str] = []
    for step_name, table, words in _OWNED_ROWS:
        if step_name in waiting:
            continue
        schema, name = table.split(".")
        has_column = await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = $1 AND table_name = $2 "
            "AND column_name = 'owner')", schema, name)
        if not has_column:
            continue
        count = await connection.fetchval(
            f"SELECT count(*) FROM {table} WHERE owner IS NULL")
        if count:
            said.append(
                f"{count} {words} have no owner, so they are on nobody's "
                "list and nobody can see them. An older release wrote them; "
                "they need an owner given by hand.")
    return said




async def check(dsn: str, *, chosen: list[Step] | None = None,
                board_owner: str | None = None) -> dict[str, Any]:
    """Whether `apply` can bring this database to the schema. Writes nothing.

    It does take a brief lock on the board's table while it rehearses the
    step that gives the board's rows an owner (see `_rehearse`).

    `{"ok", "problems": [str], "recorded": [int], "adopt": [int],
    "pending": [{"version", "name"}], "notices": [str]}`. `notices` says
    whose board the board's existing rows would become, when that step is
    pending; it is a refusal in `problems` when the step could not say, and
    also when the rehearsal could not run at all (not ok, exit 2).
    """
    if board_owner is None:
        board_owner = os.environ.get(BOARD_OWNER_VAR) or None
    connection = await asyncpg.connect(dsn)
    try:
        async with connection.transaction(readonly=True):
            plan = await _plan(connection, chosen or steps())
        if not plan["problems"]:
            await _board_owner_preview(connection, plan, board_owner)
        # Said whatever else the check found.
        plan["notices"] = [*plan.get("notices", []),
                           *await _ownerless_rows(connection, plan["run"])]
        return _report(plan)
    finally:
        await connection.close()


async def apply(dsn: str, *, chosen: list[Step] | None = None,
                board_owner: str | None = None) -> dict[str, Any]:
    """Bring the database to every step; refuse before writing if it cannot.

    Returns `{"ok": True, "adopted": [int], "applied": [int],
    "version": int, "notices": [str]}`; `notices` names whose board the
    existing board rows were given to and how many. Raises `MigrationRefused` (nothing written) or
    `MigrationFailed` (that step left nothing; earlier ones stay recorded).
    """
    chosen = chosen or steps()
    if board_owner is None:
        board_owner = os.environ.get(BOARD_OWNER_VAR) or None
    connection = await asyncpg.connect(dsn)
    notices: list[str] = []
    connection.add_log_listener(
        lambda _c, message: notices.append(str(message.message)))
    try:
        await connection.execute(
            "SELECT pg_advisory_lock(hashtextextended($1, 0))", _LOCK)
        plan = await _plan(connection, chosen)
        if not plan["problems"]:
            await _board_owner_preview(connection, plan, board_owner)
        if plan["problems"]:
            try:
                said = await _ownerless_rows(connection, plan["run"])
            except asyncpg.PostgresError:
                said = []  # the refusal already says what is wrong
            raise MigrationRefused(plan["problems"], said)
        notices.clear()  # the rehearsal's own; the real run says it again
        await connection.execute(
            "SELECT set_config($1, $2, false)",
            _BOARD_OWNER_SETTING, board_owner or "")
        adopted: list[int] = []
        applied: list[int] = []
        if plan["adopt"] or plan["run"]:
            async with connection.transaction():
                await connection.execute(
                    f"CREATE SCHEMA IF NOT EXISTS {RECORD_SCHEMA}; "
                    f"CREATE TABLE IF NOT EXISTS {RECORD} ("
                    "version integer PRIMARY KEY, name text NOT NULL, "
                    "how text NOT NULL CHECK (how IN ('ran', 'adopted')), "
                    "applied_at timestamptz NOT NULL DEFAULT now())")
                for step in plan["adopt"]:
                    await _record(connection, step, "adopted")
                    adopted.append(step.version)
        for step in plan["run"]:
            try:
                async with connection.transaction():
                    await connection.execute(step.sql)
                    await _record(connection, step, "ran")
            except asyncpg.PostgresError as error:
                raise MigrationFailed(step.version, step.name,
                                      f"{type(error).__name__}: {error}",
                                      applied) from error
            applied.append(step.version)
        version = await connection.fetchval(f"SELECT max(version) FROM {RECORD}")
        said = [n for n in notices if n.startswith("step ")]
        # Whether or not the steps said anything: rows nobody owns are told
        # on every apply, because nothing else tells anyone.
        said += await _ownerless_rows(connection, [])
        return {"ok": True, "adopted": adopted, "applied": applied,
                "version": version, "notices": said}
    finally:
        await connection.close()


async def _record(connection, step: Step, how: str) -> None:
    # Qualified: every baseline file sets `search_path` to '' for the
    # session.
    await connection.execute(
        f"INSERT INTO {RECORD} (version, name, how) VALUES ($1, $2, $3)",
        step.version, step.name, how)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m hive_data.migrate")
    parser.add_argument("command", choices=("check", "apply"))
    parser.add_argument("--dsn", default=os.environ.get("HIVE_DATABASE_URL"),
                        help="defaults to HIVE_DATABASE_URL")
    parser.add_argument(
        "--board-owner", default=os.environ.get(BOARD_OWNER_VAR),
        help="the username whose board the board's existing rows become; "
             "needed when the hive has more than one administrator "
             "(defaults to HIVE_BOARD_OWNER)")
    args = parser.parse_args(argv)
    if not args.dsn:
        parser.error("--dsn is required when HIVE_DATABASE_URL is unset")

    def emit(out: dict[str, Any], problems: list[str]) -> None:
        print(json.dumps(out))
        for problem in problems:
            print(problem, file=sys.stderr)

    try:
        if args.command == "check":
            out = asyncio.run(check(args.dsn, board_owner=args.board_owner))
            emit(out, [*out["notices"], *out["problems"]])
            return 0 if out["ok"] else 2
        out = asyncio.run(apply(args.dsn, board_owner=args.board_owner))
        emit(out, out["notices"])
        return 0
    except MigrationRefused as refused:
        emit({"ok": False, "problems": refused.problems,
              "notices": refused.notices},
             [*refused.problems, *refused.notices])
        return 2
    except MigrationFailed as failed:
        emit({"ok": False, "failed": {"version": failed.version,
                                      "name": failed.name,
                                      "error": failed.error},
              "applied": failed.applied}, [str(failed)])
        return 1
    except (OSError, asyncpg.PostgresError) as error:
        # Unreachable, refused credentials, no such database: nothing was
        # checked, so this is a problem in the same shape as the others.
        problem = f"cannot reach the database: {type(error).__name__}: {error}"
        emit({"ok": False, "problems": [problem]}, [problem])
        return 2


if __name__ == "__main__":
    sys.exit(main())
