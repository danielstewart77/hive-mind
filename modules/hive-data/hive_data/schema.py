"""The columns these operations are written against, declared.

Two uses, and the second is why it is a declaration rather than a comment.

Every read names its columns from here instead of selecting everything. A
`SELECT *` on `core.sessions` hands back `carry_forward` and
`resend_content`, which are a composed prompt and a queued message - and the
listings that read sessions answer to the service token every surface bot in
the hive holds, so one careless read publishes a conversation's context to
every bot.

And the pool checks the applied database against this when it opens. A
column named here that the database does not have otherwise arrives as a
missing key in a dict, which the first consumer reads as a value:
`session.get("rotation_armed") or 0` is "nothing armed" on the one column
whose three states decide whether a permanent session row is kept or retired.
"""

from __future__ import annotations

import re
from typing import Any

#: Every column of every `core` table these operations touch, as the applied
#: schema has it after the column-shape story.
COLUMNS: dict[str, tuple[str, ...]] = {
    "active_sessions": ("client_type", "client_ref", "session_id"),
    "auth_settings": ("key", "value"),
    "context_overhead": (
        "mind_id", "harness", "model", "surface", "tokens", "observed_at"),
    "conversations": ("id", "created_at"),
    "credentials": (
        "holder", "username", "role", "token_sha", "created_at", "revoked_at",
        "ends_at"),
    "group_members": ("group_name", "user_id"),
    "groups": ("name", "created_at"),
    "messages": (
        "id", "conversation_id", "from_mind", "to_mind", "message_number",
        "content", "rolling_summary", "metadata", "status",
        "recipient_session_id", "response_error", "timestamp"),
    "minds": (
        "mind_id", "name", "gateway_url", "model", "harness", "registered_at",
        "last_seen", "session_token", "voice", "voice_engine", "owner"),
    "secret_scopes": ("mind_name", "secret_key", "granted_at"),
    "session_memory": (
        "id", "mind_id", "mind_name", "client_ref", "conversation_id", "body",
        "created_at"),
    "session_turns": ("id", "session_id", "role", "content", "created_at"),
    #: Gateway watches (step 17, feature 2.1). Keyed on `sessions.id`, which
    #: survives a rotation, never on the conversation id a rotation replaces.
    "session_watches": (
        "watched_session_id", "sender_session_id", "task", "armed",
        "since_turn_id", "capability_digest", "created_at"),
    "session_stops": (
        "id", "session_id", "stop_key", "outcome", "wake", "turn_id",
        "answer_turn_id", "stopped_at"),
    "session_wakes": (
        "id", "watched_session_id", "sender_session_id", "stop_key",
        "outcome", "state", "turn_open", "created_at", "claimed_at",
        "delivered_at"),
    "sessions": (
        "id", "conversation_id", "surface", "surface_id", "opening_line",
        "model", "created_at", "last_active", "status", "mind_id",
        "rotation_armed", "harness_sid", "carry_forward", "carry_forward_sid",
        "carry_forward_at", "context_tokens", "context_threshold",
        "context_window", "context_observed_at", "name", "color", "effort",
        "harness", "terminal_held", "context_kind", "context_has_images",
        "context_model", "resend_content", "resend_images",
        "resend_goal_rounds", "resend_dispatched_at",
        "conversation_started_at", "context_opening_tokens",
        "context_opening_surface", "carry_forward_prompt_cap"),
    "settings": ("key", "value", "updated_at"),
    "sso_bindings": ("provider", "subject", "username", "created_at"),
    "surface_claims": (
        "mind_id", "surface", "claimed_ref", "claimed_at", "phrase_hash",
        "phrase_issued_at", "phrase_expires_at", "bot_ref", "phrase_attempts",
        "released_at"),
    #: Which person a Telegram or Discord account is (step 11). The bare
    #: name is `core`'s, like every other table above.
    "surface_accounts": ("surface", "account_ref", "username", "linked_at"),
    "users": (
        "id", "username", "password_hash", "created_at", "disabled_at",
        "must_change", "email", "domain_account", "session_version"),
    "memories": (
        "id", "mind_id", "content", "embedding", "content_search", "tags",
        "source", "data_class", "tier", "as_of", "expires_at", "superseded",
        "recurring", "codebase_ref", "created_at"),
    # Keyed `schema.table`, which the bare keys above are not. `tools` has a
    # `users` table and so does `core`, and they are different registries —
    # the console's people and hive-tools' own. A bare `"users"` was already
    # spoken for, so this is the day the comment below stopped being a
    # warning and became the rule for anything outside `core` and `memory`.
    "tools.api_tokens": (
        "id", "name", "token_hash", "created_at", "last_used_at",
        "revoked_at"),
    "tools.hitl_requests": (
        "id", "tool_name", "caller_mind", "params_json", "status",
        "created_at", "expires_at", "decided_at", "tool_method", "tool_path",
        "tool_body", "outcome_ok", "outcome_status", "outcome_body",
        "outcome_at", "decided_by", "announce_state", "announce_text",
        "announce_detail", "announce_at", "owner", "connection_id"),
    "tools.sudo_grants": (
        "id", "tool_name", "caller_mind", "granted_at", "expires_at", "owner",
        "connection_id"),
    #: A person's own connected Google and LinkedIn (step 27). `token` is the
    #: sign-in itself and is private: only the operation that uses it names it.
    "tools.connections": (
        "id", "person_id", "service", "token", "account", "connected_at",
        "refreshed_at", "broken_at", "broken_reason"),
    "tools.tool_hitl_settings": ("tool_name", "mode", "sudo_timeout_minutes"),
    "tools.users": (
        "id", "username", "password_hash", "is_admin", "created_at",
        "disabled_at"),
    # Dotted for the same reason `tools` is: `board` has a `requirements`
    # column on two of its tables and the console's own people live in
    # `core.users`, not here. Nothing in this schema may claim a bare name.
    "board.capability_node_settings": ("node_id", "endpoint", "updated_at"),
    "board.design_notices": (
        "id", "design_id", "kind", "page", "body", "created_at", "claimed_at",
        "delivered_at",
        #: Whose it is (step 25): the session's owner, in lower case.
        "owner"),
    "board.design_sessions": (
        "id", "title", "conversation_id", "surface", "mind_id", "repos",
        "requirements", "tests", "functions", "accepted", "stale", "revision",
        "created_at", "updated_at",
        #: The person who started it (step 25): a username in lower case.
        "owner"),
    "board.edge_mind_settings": (
        "name", "profile", "role", "deployment", "updated_at"),
    "board.operation_requesters": ("request_id", "username", "created_at"),
    "board.work_items": (
        "id", "kind", "parent_id", "title", "status", "position",
        "description", "requirements", "acceptance_criteria", "qa_tests",
        "subtype",
        #: The permanent whole-number ID (step 14), one count across every
        #: kind. The text `id` stays the key everything references.
        "item_number",
        #: When its status moved into done (step 15), stamped by the
        #: database and cleared when the item is reopened. Nobody sets it.
        "done_at",
        #: Whose board the row is on (step 24): a username in lower case.
        "owner"),
    #: The files a work item carries (step 12), keyed by the item's id.
    "board.work_item_attachments": (
        "id", "item_id", "filename", "content_type", "size_bytes", "content",
        "created_at"),
    #: Role Management (step 16, feature 10.18).
    "board.roles": (
        "id", "slug", "name", "skills", "hooks", "tools",
        "kept_against", "created_at", "updated_at",
        #: The model tier a role suggests (step 18): advice, never a rule.
        "suggested_tier"),
    "board.managed_minds": ("mind_id", "managed_at"),
    "board.mind_roles": ("mind_id", "role_id", "assigned_at"),
    "board.skill_submissions": (
        "id", "skill", "submitted_by", "by_owner", "new_skill", "repository",
        "branch", "pr_number", "pr_url", "merged_at", "closed_at",
        "checked_at", "created_at"),
    #: Access apart from roles (step 29, feature 2.52): one named thing a
    #: mind may reach, given to a mind or to a group of minds, beside a
    #: single decision per mind and access that beats both for that mind.
    "board.mind_groups": ("id", "name", "created_at"),
    "board.mind_group_members": ("group_id", "mind_id", "joined_at"),
    "board.group_access": ("group_id", "access", "given_at"),
    "board.mind_access": ("mind_id", "access", "state", "decided_at"),
    #: A role given to a group of minds (step 30): every mind in the group
    #: holds it while it is in the group.
    "board.group_roles": ("group_id", "role_id", "given_at"),
    #: The chief of staff's ledger (step 6). Dotted like every schema
    #: after `core`.
    "staff.statuses": ("name",),
    "staff.tasks": (
        "id", "name", "description", "status", "created_at", "updated_at",
        "stopped_at", "woken_at", "board_item", "question",
        #: When its status moved into done (step 15), stamped by the
        #: database from the row's own `updated_at`. Nobody sets it.
        "done_at"),
    "staff.task_sessions": ("session_id", "task_id", "attached_at"),
    #: The sub-agents a mind has spawned. Step 9 made this for the chief's
    #: own delegates, which register themselves because nothing outside a
    #: mind's turn can see one; step 10 widened it to the children a harness
    #: reports, which know a mind and a conversation rather than a task.
    "staff.agents": (
        "id", "task_id", "brief", "about", "outcome", "started_at",
        "finished_at", "mind_id", "agent_type", "session_id",
        "conversation_ref", "parent_agent_id", "active_at",
        #: What the child has in flight (step 19): the tool call, when it
        #: began, when it was last seen thinking, and what its reporter is
        #: able to see at all.
        "tool", "tool_started_at", "thinking_at", "reports_tools",
        "reports_thinking", "reports_output"),
    #: Lucent's half. Qualified keys, not bare ones, and that is the point:
    #: `credentials` exists in both `core` and `memory`, the 12 holders that
    #: appear in both share no `token_sha`, and a bare name could only ever
    #: mean one of them.
    "memory.nodes": (
        "id", "mind_id", "type", "name", "first_name", "last_name",
        "properties", "data_class", "tier", "source", "as_of", "created_at",
        "updated_at", "owner"),
    "memory.edges": (
        "id", "mind_id", "source_id", "target_id", "type", "as_of", "source",
        "data_class", "tier", "created_at", "properties", "owner"),
    "memory.soul_changes": (
        "id", "node_id", "mind_name", "mind_id", "actor", "reason",
        "before_json", "after_json", "at", "created_at"),
    "memory.shared_rule_changes": (
        "id", "memory_id", "mind_id", "kind", "before_content",
        "after_content", "tier", "data_class", "tags", "source", "at",
        "announced_at", "announce_error", "announce_state", "announce_text",
        "announce_taken_at"),
    "memory.schema_types": ("name", "kind", "property_schema", "created_at"),
    "memory.schema_edges": (
        "name", "source_type", "target_type", "attr_schema", "symmetric",
        "created_at"),
    "memory.credentials": (
        "holder", "username", "role", "mind_id", "token_sha", "created_at",
        "revoked_at"),
}

#: The Postgres schema a declared table lives in. Absent means `core`, which
#: is where all but one of them are.
#:
#: A map rather than qualified keys in `COLUMNS`, because the bare name is
#: what every operation passes and what every error message reads better
#: with. A bare `"credentials"` here means the `core` one, and they are NOT
#: the same registry as lucent's - 12 holders appear in both and none of the
#: 12 share a `token_sha`. Lucent's tables are therefore declared in
#: `COLUMNS` under qualified keys (`memory.credentials` and the rest), which
#: `schema_of` reads directly and this map never sees.
SCHEMAS: dict[str, str] = {
    "memories": "memory",
}


def schema_of(table: str) -> str:
    """The Postgres schema a declared table lives in."""
    if "." in table:
        return table.split(".", 1)[0]
    return SCHEMAS.get(table, "core")


def bare(table: str) -> str:
    """A declared key without the schema it may carry.

    `information_schema` answers in two columns, so every lookup against the
    applied database needs the table name on its own. A dotted key is the
    only form that can name two tables of the same name in two schemas, and
    the bare name is still what Postgres calls the table.
    """
    return table.split(".", 1)[1] if "." in table else table


def qualified(table: str) -> str:
    """A table's name as a statement has to spell it."""
    return f'{schema_of(table)}."{bare(table)}"'

#: Columns a caller must ask for by name. A session listing answers to the
#: service token every surface bot holds, and these two are a composed system
#: prompt and a queued user message.
PRIVATE: dict[str, frozenset[str]] = {
    #: The credential the gateway authenticates to a mind with. The edge
    #: design says in as many words that it is stripped from every mind
    #: listing, because those listings answer to the service token every
    #: surface bot in the hive holds. A listing that merely *includes* the
    #: key is how that gets missed: nothing looks wrong.
    "minds": frozenset({"session_token"}),
    #: The bearer digest. Reading it is how one holder authenticates as
    #: another.
    "credentials": frozenset({"token_sha"}),
    "users": frozenset({"password_hash"}),
    #: The same two reasons as above, in hive-tools' own registries: the
    #: bearer digest a caller authenticates with, and a password hash.
    "tools.api_tokens": frozenset({"token_hash"}),
    "tools.users": frozenset({"password_hash"}),
    #: A person's sign-in at Google or LinkedIn. Reading it is acting as that
    #: person at a third party; the listing the hive site shows leaves it out.
    "tools.connections": frozenset({"token"}),
    #: What a gated call was actually called with. The approvals queue is a
    #: listing, and these two are the captured request body of every tool
    #: call a person was asked to approve — on live data the newest fifty
    #: rows carry three megabytes of it, some of it holding credentials. The
    #: page this listing is modelled on selects neither. The replay path,
    #: which genuinely needs the body, names it.
    #:
    #: `outcome_body` for the same reason: it is whatever the replayed tool
    #: answered, which for a browser or a mail read can be a page of text,
    #: and the queue shows none of it. `request_outcome` names it.
    "tools.hitl_requests": frozenset({"params_json", "tool_body",
                                      "outcome_body", "announce_text"}),
    #: The 4096 floats. Private because no caller reading memories wants
    #: them: lucent has never returned an embedding, and a listing that
    #: included one hands back 4096 numbers per row, as a 50,000-character
    #: literal over the wire, on a route called every turn. A caller that
    #: genuinely needs the vector asks for it by name.
    #:
    #: The searchable form of the text, not the text. It is a tsvector, it
    #: is the size of the content again, and asyncpg has no codec for it, so
    #: a listing that selected it would hand every caller a large string of
    #: lexeme positions nobody asked for. Declared so the drift check sees
    #: it; private so no read returns it.
    "memories": frozenset({"content_search", "embedding"}),
    #: The file itself. Up to ten megabytes a row, and every listing of an
    #: item's attachments is metadata: a listing that carried the bytes is
    #: every image on an item sent again each time its page opens. The one
    #: read that serves the file names it.
    "board.work_item_attachments": frozenset({"content"}),
    "sessions": frozenset({
        "carry_forward", "carry_forward_sid", "carry_forward_at",
        "carry_forward_prompt_cap", "resend_content", "resend_images",
        "resend_goal_rounds", "resend_dispatched_at",
    }),
}

#: Columns the database generates. An insert naming one is refused: Postgres
#: accepts a value on a `GENERATED BY DEFAULT` column and does not advance
#: the sequence, so the row lands and the next insert collides.
GENERATED: dict[str, frozenset[str]] = {
    "session_memory": frozenset({"id"}),
    "session_turns": frozenset({"id"}),
    "users": frozenset({"id"}),
    "tools.api_tokens": frozenset({"id"}),
    "tools.sudo_grants": frozenset({"id"}),
    "tools.users": frozenset({"id"}),
    "tools.connections": frozenset({"id"}),
    "board.design_notices": frozenset({"id"}),
    "board.work_item_attachments": frozenset({"id"}),
    "board.roles": frozenset({"id"}),
    "board.skill_submissions": frozenset({"id"}),
    "board.mind_groups": frozenset({"id"}),
    #: GENERATED ALWAYS (step 14): an item's ID is the database's to issue
    #: and nobody's to set, on a create or afterwards.
    "board.work_items": frozenset({"item_number"}),
    #: `content_search` is GENERATED ALWAYS, not BY DEFAULT: Postgres
    #: refuses a value for it outright. Named here so the refusal happens
    #: before the statement is built, with a sentence saying why, rather
    #: than arriving from the server as a syntax-shaped error.
    "memories": frozenset({"id", "content_search"}),
    "memory.nodes": frozenset({"id"}),
    "memory.edges": frozenset({"id"}),
    "memory.soul_changes": frozenset({"id"}),
    "memory.shared_rule_changes": frozenset({"id"}),
}


#: Columns whose *type* is checked at startup, not only their name.
#:
#: Names alone are not enough for these. A `memory.memories.embedding`
#: left as `bytea` passes a name check, and then asyncpg — with the vector
#: codec registered but the column not actually a vector — hands the row
#: back as raw bytes, or, the other way round, hands an unregistered vector
#: back as a 50KB `str`. Neither raises. Both make every similarity number
#: wrong in a way that reads as a working search, and a dimension check
#: written the obvious way measures characters instead of dimensions.
#:
#: `udt_name` as Postgres spells it, which is why it is `tsvector` rather
#: than `TSVECTOR` and `vector` rather than `vector(4096)`.
TYPED: dict[tuple[str, str], str] = {
    ("memories", "embedding"): "vector",
    ("memories", "content_search"): "tsvector",
    #: A file kept as text would come back as a `str` asyncpg decoded, and
    #: an image is not text: the bytes served would not be the bytes kept.
    ("board.work_item_attachments", "content"): "bytea",
}


def key(table: str) -> tuple[str, str]:
    """A declared table as `information_schema` keys it."""
    return (schema_of(table), bare(table))


def qualified_name(table: str) -> str:
    """A declared table as a sentence names it, unquoted."""
    return f"{schema_of(table)}.{bare(table)}"


def public(table: str) -> tuple[str, ...]:
    """Every column of a table except the ones a caller must name."""
    private = PRIVATE.get(table, frozenset())
    return tuple(c for c in COLUMNS[table] if c not in private)


def select_list(table: str, columns: tuple[str, ...] | None = None) -> str:
    """A column list for a SELECT, qualified and quoted."""
    chosen = columns if columns is not None else public(table)
    unknown = [c for c in chosen if c not in COLUMNS[table]]
    if unknown:
        raise KeyError(
            f"{qualified_name(table)} has no column(s) {unknown}. The declared "
            "columns "
            "are the ones these operations are written against; a name not "
            "among them is a typo, not a column.")
    return ", ".join(f'"{c}"' for c in chosen)


#: The one schema every install has. A deployment can decline to create any
#: of the others — comms runs `core` and nothing else, and the health context
#: is the one a corporate install deliberately does not create — but a
#: database with no `core` is not this hive's database.
REQUIRED_SCHEMA = "core"


async def _present_schemas(connection: Any) -> set[str]:
    """Which of the declared schemas this database actually has.

    An absent schema is a context this deployment does not run, not a
    mismatch. The distinction matters in both directions: declaring a
    `memory` table must not stop comms — which uses none of them — from
    opening a pool at all, and a `memory` schema that *is* there still has
    every column and type checked.
    """
    wanted = sorted({schema_of(table) for table in COLUMNS})
    rows = await connection.fetch(
        "SELECT schema_name FROM information_schema.schemata "
        "WHERE schema_name = ANY($1)", wanted)
    return {row["schema_name"] for row in rows}


async def _sequences_behind(connection: Any,
                            declared: set[str]) -> list[str]:
    """Identity sequences whose next value a row already occupies.

    Checked at startup for the same reason the column names are: the failure
    it prevents arrives at a call site as something else entirely, and is
    unrecoverable there.
    """
    out: list[str] = []
    for table, generated in GENERATED.items():
        # `declared` is the tables this database actually has, so a context
        # it does not run — or one whose schema exists with no tables in it
        # — is skipped. `pg_get_serial_sequence` raises on a table that is
        # not there, which would make the probe the failure.
        if table not in declared:
            continue
        for column in sorted(generated):
            where = schema_of(table)
            # The sequence is asked for on its own, before anything reads the
            # column. `GENERATED` holds every column the database fills in,
            # and not all of them are identities — `memories.content_search`
            # is a generated tsvector, and `max()` of one is not a function
            # that exists. Asking in one statement made that a hard failure
            # at startup for every consumer.
            sequence = await connection.fetchval(
                "SELECT pg_get_serial_sequence($1, $2)",
                f"{where}.{bare(table)}", column)
            if sequence is None:
                continue
            row = await connection.fetchrow(
                f'SELECT max("{column}") AS "top" FROM {qualified(table)}')
            if row is None or row["top"] is None:
                continue
            # Read off the sequence relation itself. `pg_sequences` carries
            # `last_value` but not `is_called`, and the difference is
            # exactly one: a sequence that has never been called will
            # issue `last_value`, one that has will issue the next.
            state = await connection.fetchrow(
                f"SELECT last_value, is_called FROM {sequence}")
            if state is None:
                continue
            nextval = int(state["last_value"]) + (
                1 if state["is_called"] else 0)
            if nextval <= int(row["top"]):
                out.append(
                    f"{where}.{bare(table)}.{column} would next issue {nextval} "
                    f"and row {int(row['top'])} already exists")
    return out


def _strip_outer_parens(expr: str) -> str:
    """Strip the parentheses that wrap the whole expression, and no others."""
    while expr.startswith("(") and expr.endswith(")"):
        depth = 0
        wraps_whole = True
        for i, ch in enumerate(expr):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != len(expr) - 1:
                    wraps_whole = False
                    break
        if not wraps_whole:
            break
        expr = expr[1:-1].strip()
    return expr


def _split_top_level(expr: str, keyword: str) -> list[str]:
    """Split on a SQL keyword at parenthesis depth zero, outside literals."""
    parts: list[str] = []
    depth = 0
    in_string = False
    current: list[str] = []
    upper = expr.upper()
    kw_len = len(keyword)
    i = 0
    while i < len(expr):
        ch = expr[i]
        if in_string:
            current.append(ch)
            if ch == "'":
                if i + 1 < len(expr) and expr[i + 1] == "'":
                    current.append("'")
                    i += 1
                else:
                    in_string = False
            i += 1
            continue
        if ch == "'":
            in_string = True
            current.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif (depth == 0 and upper.startswith(keyword, i)
              and (i == 0 or not upper[i - 1].isalnum())
              and (i + kw_len >= len(expr) or not upper[i + kw_len].isalnum())):
            parts.append("".join(current))
            current = []
            i += kw_len
            continue
        current.append(ch)
        i += 1
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


def _outcome_clause_allows_stopped(clause: str) -> bool:
    """Whether one clause of a check allows the 'stopped' value."""
    clause = _strip_outer_parens(clause.strip())
    negates = re.match(r"NOT\s+", clause, re.IGNORECASE)
    if negates:
        # NOT inverts its operand, whatever the operand joins: the check
        # allows 'stopped' when the negated expression does not.
        return not _outcome_check_allows_stopped(clause[negates.end():])
    literals = re.findall(r"'([^']*)'", clause)
    if not literals:
        # A clause with no values restricts no outcome — except one that
        # allows only NULL: on a NOT NULL outcome column that branch is
        # never true, and it refuses every value, 'stopped' included
        # (PR 501 Nit 1 of the re-review, the edges pass' completion).
        if re.search(r"\bIS\s+NULL\b", clause, re.IGNORECASE):
            return False
        return True
    # A clause that negates its values — PostgreSQL renders NOT IN as
    # `NOT (outcome = ANY (...))`, and `<>` and `!=` exclude a value —
    # allows 'stopped' when it is not among them. The scan reads the
    # clause with its string contents masked, so a value that merely
    # holds the word NOT is not read as a negation of the clause. The
    # DISTINCT FROM operators are read as what they are first: IS
    # DISTINCT FROM negates its equality, as <> does, and the NOT of
    # IS NOT DISTINCT FROM belongs to the operator and negates nothing —
    # read as a negation of the clause it let a narrow check name a
    # second column and pass the fallback (PR 501 Nit 5). No stored
    # check is rendered with the IS NOT DISTINCT FROM operator, though:
    # PostgreSQL writes `a IS NOT DISTINCT FROM b` as
    # `NOT (a IS DISTINCT FROM b)`, which the NOT recursion above reads
    # through the IS DISTINCT FROM reading — the substitution for the
    # operator as written is for text handed to the pattern judgement
    # that way, never for database text (PR 501 Nit 8).
    masked = re.sub(r"'[^']*'", "''", clause)
    masked = re.sub(r"\bIS\s+NOT\s+DISTINCT\s+FROM\b", "IS", masked,
                    flags=re.IGNORECASE)
    masked = re.sub(r"\bIS\s+DISTINCT\s+FROM\b", "<>", masked,
                    flags=re.IGNORECASE)
    negated = bool(re.search(r"\bNOT\b|<>|!=", masked, re.IGNORECASE))
    return ("stopped" not in literals) if negated else ("stopped" in literals)


def _outcome_check_allows_stopped(definition: str) -> bool:
    """Whether a CHECK on the outcome column allows the 'stopped' value.

    What a check allows is the question, not what it is named. A value
    list — an IN list, which PostgreSQL renders as
    `= ANY (ARRAY['ended'::text, ...])` — allows 'stopped' only when
    'stopped' is among its values; a clause that negates its values
    allows it when 'stopped' is not among the excluded values. A clause
    with no values in it restricts no outcome — `IS NOT NULL` and the
    like — and allows it. A compound check is judged clause by clause,
    each clause by its own operator: a NOT or <> anywhere in the
    definition does not turn every literal in every clause into an
    exclusion (PR 501 Nit 1 of the re-review).

    It is the pattern judgement `verify` falls back to when the database
    cannot weigh a check against the outcome value alone; the database is
    asked first (PR 501 Nit 2 of the re-review).
    """
    body = definition.strip()
    if body.upper().startswith("CHECK"):
        body = body[len("CHECK"):].strip()
    body = _strip_outer_parens(body)
    # An OR of AND-clauses: the check allows 'stopped' when any branch
    # allows it, and a branch allows it when every clause in it does.
    branches = _split_top_level(body, "OR")
    if len(branches) > 1:
        return any(all(_outcome_clause_allows_stopped(c)
                       for c in _split_top_level(b, "AND"))
                   for b in branches)
    return all(_outcome_clause_allows_stopped(c)
               for c in _split_top_level(body, "AND"))


def _check_expression(definition: str) -> str:
    """A check's expression as the database rendered it: the CHECK wrapper
    and any trailing constraint attributes — NO INHERIT, NOT VALID,
    DEFERRABLE, NOT DEFERRABLE, INITIALLY DEFERRED or IMMEDIATE — stripped,
    the expression whole."""
    expression = definition.strip()
    if expression.upper().startswith("CHECK"):
        expression = expression[len("CHECK"):].strip()
    return re.sub(
        r"(?:\s+(?:NO\s+INHERIT|NOT\s+VALID|DEFERRABLE|NOT\s+DEFERRABLE"
        r"|INITIALLY\s+(?:DEFERRED|IMMEDIATE)))+\s*$",
        "", expression, flags=re.IGNORECASE)


async def _database_says_allows_stopped(
        connection: Any, definition: str) -> bool | None:
    """Whether the database itself says the check allows 'stopped'.

    The definition is the check's own expression as the database rendered
    it; it is evaluated here with ``outcome`` set to ``'stopped'`` — the
    question the refusal answers, answered by the database that owns the
    answer rather than read off the definition's text. A pattern scan over
    the text passed checks that refuse 'stopped': the NOT of
    IS NOT DISTINCT FROM read as a negation of the clause, and a clause
    with no values taken as allowing everything (PR 501 Nit 2 of the
    re-review).

    A CHECK refuses only FALSE: an expression weighing NULL for 'stopped'
    — an OR with a null term, a CASE with no else — accepts the row, and
    the database's answer is "allows", read as such and not as a refusal.

    None when the database cannot answer it this way — an expression
    weighing columns beside the outcome one has no place in a probe
    holding the outcome column alone — and the pattern judgement weighs it
    then, as it always has. Only that unweighable shape falls back: a
    cancellation of the probe is not an answer about the check, and it
    propagates rather than handing the verdict to a scan that passed the
    very shapes this ask exists to refuse (PR 501 Nit 2, the edges pass).

    Any other database error weighing the check — a cast the outcome value
    cannot take, a function that does not exist — is not an answer either:
    it refuses as a StopOutcomeNarrow carrying the driver's error, naming
    the check and the step that widens it, instead of reaching the operator
    as the driver's own sentence (PR 501 Minor 3). Cancellations and
    statement timeouts still propagate as what they are, and so does the
    server having gone away under us — a restart, an administrative
    shutdown, a crash, a connection closed mid-statement: nothing was
    weighed, and the pool's own taxonomy calls those Unreachable rather
    than a refusal naming a check and a step (PR 501 Minor 3, the edges
    pass). So do resource failures and transaction rollbacks — out of
    memory, disk full, a hot standby's recovery conflict cancelling the
    probe: errors that say nothing about the check, and would point the
    operator at applying a migration for the server's own problem (PR 501
    Minor 7).
    """
    import asyncpg
    try:
        result = await connection.fetchval(
            f"SELECT ({_check_expression(definition)}) "
            "FROM (SELECT 'stopped'::text AS outcome) AS probe")
    except asyncpg.exceptions.UndefinedColumnError:
        return None
    except asyncpg.exceptions.QueryCanceledError:
        # A statement timeout is not an answer about the check, and it is
        # not a refusal: it propagates as what it is (PR 501 Minor 3).
        raise
    except (asyncpg.PostgresConnectionError,
            asyncpg.OperatorInterventionError,
            asyncpg.exceptions.InsufficientResourcesError,
            asyncpg.exceptions.TransactionRollbackError):
        # The two classes pool.translate names "the server went away under
        # us", and every connection-death shape lives under one of them.
        # The conversion below must not swallow them into a refusal naming
        # a check and a step: a service booting inside a restart window
        # would be sent to apply step 28 for a server that is simply down.
        # Resource failures — out of memory, disk full — and transaction
        # rollbacks, a hot standby's recovery conflict among them (SQLSTATE
        # 40001), say nothing about the check either: the operator is sent
        # to the server's own problem, not to a migration (PR 501 Minor 7).
        raise
    except asyncpg.PostgresError as exc:
        from .errors import StopOutcomeNarrow
        raise StopOutcomeNarrow(
            "the database refused to weigh the outcome check " + definition +
            " against 'stopped': " + str(exc) + ". A check the database "
            "refuses to weigh cannot be shown to allow 'stopped', and a "
            "turn stopped on request cannot be recorded, its stop is never "
            "written and its watcher is never woken. Migration step 28 "
            "widens these checks — apply it before starting this release "
            "(python -m hive_data.migrate check, then apply, from the "
            "hive-comms container).") from exc
    # NULL is no row's refusal: the probe holds one row and the expression
    # weighed it to NULL, so the check accepts the stopped insert.
    return True if result is None else bool(result)


async def verify(connection: Any) -> None:
    """Check the applied schema against what is declared here.

    Run when the pool opens, so a mismatch is a process that refuses to
    start rather than a value that quietly reads as absent on the first
    conversation that needs it.

    Extra columns in the database are not a mismatch: a column added for
    something else is none of this package's business. A column declared
    here and missing there is, because every read names it.
    """
    from .errors import SchemaMismatch, SequenceBehind, StopOutcomeNarrow

    present = await _present_schemas(connection)
    if REQUIRED_SCHEMA not in present:
        raise SchemaMismatch(
            f"the database has no {REQUIRED_SCHEMA} schema. Every operation "
            "in this package but the memory ones is written against it, so "
            "this is either an empty database or the wrong one — not a "
            "deployment that declined to run a context.")
    declared = {t for t in COLUMNS if schema_of(t) in present}
    rows = await connection.fetch(
        "SELECT table_schema, table_name, column_name, data_type, udt_name "
        "FROM information_schema.columns WHERE table_schema = ANY($1)",
        sorted(present))
    applied: dict[tuple[str, str], dict[str, str]] = {}
    for row in rows:
        applied.setdefault(
            (row["table_schema"], row["table_name"]), {}
        )[row["column_name"]] = row["udt_name"]

    # A schema that exists and holds none of its declared tables is a
    # context nobody created — `CREATE SCHEMA` on its own is not one — and
    # not drift. The distinction is load-bearing: every service in the hive
    # shares this database, so a half-run migration that made the schema and
    # no tables would otherwise stop comms, lucent and every mind from
    # opening a pool over a context none of them use. A schema holding
    # *some* of its tables is drift, and still refuses.
    empty = {
        schema for schema in present
        if not any(key(table) in applied
                   for table in declared if schema_of(table) == schema)
    } - {REQUIRED_SCHEMA}
    declared = {t for t in declared if schema_of(t) not in empty}
    missing_tables = sorted(
        qualified_name(table)
        for table in declared
        if key(table) not in applied)
    missing_columns = sorted(
        f"{qualified_name(table)}.{column}"
        for table, columns in COLUMNS.items()
        if table in declared and key(table) in applied
        for column in columns
        if column not in applied[key(table)]
    )
    wrong_types = sorted(
        f"{qualified_name(table)}.{column} is "
        f"{applied[key(table)][column]} where these "
        f"operations are written against {expected}"
        for (table, column), expected in TYPED.items()
        if table in declared and key(table) in applied
        and column in applied[key(table)]
        and applied[key(table)][column] != expected
    )
    # Reported before the sequence probe below, and the order is the finding
    # rather than a tidiness preference. `pg_get_serial_sequence` raises on a
    # table or column that is not there, so a `memories` or `users` missing a
    # declared column used to come back as the driver's own sentence about
    # that one column - and anything else that had drifted went unmentioned.
    # The operator fixed the column they were told about, restarted, and got
    # the rest of the drift on the next boot.
    causes = {}
    if missing_tables:
        # The record is migrate's: a function-level import, because
        # migrate imports this module at its own.
        from . import migrate
        causes = await migrate.absent_table_causes(
            connection, missing_tables)
        # The weighing reads the record and re-checks the tables in one
        # snapshot: a table an apply committed after the read above made
        # is not absent and is named in no cause (PR 510 minor, Nagatha),
        # so it leaves the list and the refusal speaks only of what is
        # still absent.
        missing_tables = [t for t in missing_tables if t in causes]
    if missing_tables or missing_columns or wrong_types:
        _refuse(missing_tables, missing_columns, wrong_types, causes)

    # The outcome checks on the stop and wake records must allow the outcome
    # these operations write for a turn cut short on request. What a check
    # allows is the question, not what it is named: step 17's checks were
    # inline and unnamed, and step 28 widened them whatever their name. A
    # database without that widening refuses here at startup — every
    # 'stopped' insert would be refused, the stop never recorded and the
    # watcher never woken — rather than starting clean and failing at the
    # first stopped turn (PR 501 Minor 3).
    outcome_checks = await connection.fetch(
        "SELECT t.relname AS table_name, c.conname, "
        "pg_catalog.pg_get_constraintdef(c.oid) AS definition, "
        "a.attname AS referenced_column "
        "FROM pg_catalog.pg_constraint c "
        "JOIN pg_catalog.pg_class t ON t.oid = c.conrelid "
        "JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
        "LEFT JOIN pg_catalog.pg_depend d "
        "ON d.objid = c.oid "
        "AND d.classid = 'pg_catalog.pg_constraint'::regclass "
        "AND d.refclassid = 'pg_catalog.pg_class'::regclass "
        "LEFT JOIN pg_catalog.pg_attribute a "
        "ON a.attrelid = c.conrelid AND a.attnum = d.refobjsubid "
        "WHERE n.nspname = 'core' "
        "AND t.relname IN ('session_stops', 'session_wakes') "
        "AND c.contype = 'c'")
    # The checks weighed are the ones on the outcome column itself, and
    # the ones that reference no column at all: a check allows 'stopped'
    # when its value list holds it or lists no values at all. A substring
    # match over every check on the table passed a narrow outcome check
    # beside another check that merely mentioned the word, and refused a
    # table carrying no outcome check at all — which allows everything,
    # 'stopped' included (PR 501 Nit 3).
    definitions: dict[tuple[str, str], str] = {}
    touches_outcome: set[tuple[str, str]] = set()
    touches_any_column: set[tuple[str, str]] = set()
    for row in outcome_checks:
        con = (row["table_name"], row["conname"])
        definitions[con] = row["definition"]
        if row["referenced_column"] is not None:
            touches_any_column.add(con)
        if row["referenced_column"] == "outcome":
            touches_outcome.add(con)
    outcome_by_table: dict[str, list[str]] = {}
    for con, definition in definitions.items():
        # A constant check — `CHECK (false)` — depends on no column, so
        # the pg_depend join kept it precisely because it references none,
        # and it was never weighed: yet it refuses every row the table
        # would take, 'stopped' included (PR 501 Nit 6). It is weighed
        # like any other now, the probe answering it against 'stopped'; a
        # check on a column beside the outcome is still not, for it cannot
        # refuse the stopped outcome on its own (PR 501 Nit 3).
        if con in touches_outcome or con not in touches_any_column:
            outcome_by_table.setdefault(con[0], []).append(definition)

    async def _allows_stopped(definition: str) -> bool:
        # The database is asked first: the check's own expression,
        # evaluated with outcome set to 'stopped' (PR 501 Nit 2 of the
        # re-review). A check the database cannot weigh this way — one
        # weighing columns beside the outcome — falls back to the pattern
        # judgement, exactly as it was always weighed before.
        database_says = await _database_says_allows_stopped(
            connection, definition)
        if database_says is not None:
            return database_says
        # The definition as the database rendered it, with the trailing
        # constraint attributes stripped: the clause scan reads the NOT of
        # a trailing NOT VALID or NOT DEFERRABLE as a negation of the
        # clause it lands in, which let a narrow second-column check pass
        # and refused a wide one (PR 501 Minor 6).
        return _outcome_check_allows_stopped(_check_expression(definition))

    # A plain loop, not a generator expression: an await anywhere inside a
    # generator expression — its element or its condition — makes the whole
    # expression an async generator, which `sorted` cannot iterate, and
    # verify raised TypeError on every database before any check was
    # weighed, a fully migrated one included (PR 501 Critical 1). The
    # tables are named in sorted order already.
    narrow_outcome: list[str] = []
    for table in ("session_stops", "session_wakes"):
        if not all([await _allows_stopped(definition)
                    for definition in outcome_by_table.get(table, ())]):
            narrow_outcome.append(f"core.{table}")
    if narrow_outcome:
        raise StopOutcomeNarrow(
            "the outcome checks on " + ", ".join(narrow_outcome) +
            " do not allow 'stopped': a turn stopped on request cannot be "
            "recorded, its stop is never written and its watcher is never "
            "woken. Migration step 28 widens these checks — apply it before "
            "starting this release (python -m hive_data.migrate check, then "
            "apply, from the hive-comms container).")

    behind = await _sequences_behind(connection, declared)
    if behind:
        raise SequenceBehind(
            "identity sequences are behind the rows already in their "
            "tables: " + "; ".join(behind) + ". A bulk load that inserted "
            "explicit ids does this — Postgres takes them on a GENERATED BY "
            "DEFAULT column without advancing the sequence — and the next "
            "insert then collides on a key that is already there. It "
            "collides as a uniqueness conflict, which is the one outcome a "
            "caller is told is benign, so a ledger would record nothing "
            "while reporting a harmless duplicate. Run setval on each.")

    return None


def _refuse(missing_tables: list[str], missing_columns: list[str],
            wrong_types: list[str], causes: dict[str, Any]) -> None:
    """Refuse to open, naming everything that has drifted at once.

    Steps 29 and 30 follow step 28, so a database stopped before step 28
    refuses here, on the missing access tables, before the outcome checks
    are ever weighed (PR 503 Minor 1, Bob) — and the refusal says the
    repair beside the naming. Each absent table is weighed against the
    migration record and named with the one cause that is true for it
    (story 1149): a step this database has not had applied makes it, and
    check-then-apply is the repair; a step it has had applied made it and
    the table was removed after the record, so apply runs nothing recorded
    and the repair is a backup taken before the removal, if the contents
    mattered, or re-running the step that makes it. A table no shipped
    step makes cannot be weighed and keeps the two-cause sentence of
    PR 503 (Nagatha)."""
    from .errors import SchemaMismatch

    parts = []
    if missing_tables:
        parts.append("tables absent: " + ", ".join(missing_tables))
    if missing_columns:
        parts.append("columns absent: " + ", ".join(missing_columns))
    if wrong_types:
        parts.append("columns of the wrong type: " + "; ".join(wrong_types))
    repair = _absent_table_repair(missing_tables, causes)
    raise SchemaMismatch(
        "the applied schema is not the one these operations were written "
        "against — " + "; ".join(parts) + ". Refusing at startup rather "
        "than at the call site: a column this package names and the "
        "database does not have arrives as a missing dict key, and a "
        "missing key reads as a value." + repair)


def _absent_table_repair(missing_tables: list[str],
                         causes: dict[str, Any]) -> str:
    """The refusal's sentence for the absent tables: each one named with
    its weighed cause, then the repairs those causes need. Empty when no
    table is absent.

    Tables whose step is still pending are named together under the step
    that makes them — the common case is a hive a few steps behind, and
    one sentence per step says the cause for every table it makes — and
    the apply command follows them, because it is the repair for exactly
    those. Removed tables are named one by one with their recorded step,
    each followed by the repair that cause needs. A removed table whose
    making step is still pending is told apply brings it back empty,
    because apply runs that step. Removed tables with no pending maker
    are named together in the sentence that says apply runs nothing the
    record already holds — naming them, so the sentence cannot be read
    against a table apply brings back — and are told the repair that
    cause needs: a backup taken before the removal, if the contents
    mattered, or re-running the step. A table no shipped step makes
    cannot be weighed and keeps the two-cause sentence of PR 503, with
    the apply command after it.
    """
    pending_by_step: dict[tuple[int, str], list[str]] = {}
    dropped: list[tuple[str, Any]] = []
    unweighed: list[str] = []
    for table in missing_tables:
        cause = causes.get(table)
        if cause is None or cause.kind == "unknown":
            unweighed.append(table)
        elif cause.kind == "unapplied":
            pending_by_step.setdefault(
                (cause.version, cause.name), []).append(table)
        else:
            dropped.append((table, cause))

    sentences: list[str] = []
    for version, name in sorted(pending_by_step):
        sentences.append(
            f"Step {version} ({name}) makes "
            f"{_said_list(pending_by_step[(version, name)])}, "
            "and this database has not had it applied")
    if unweighed:
        sentences.append(
            "The absent tables " + ", ".join(unweighed) +
            " have two possible causes: a migration step this database "
            "has not had applied, or a table dropped after its step was "
            "recorded")
    if pending_by_step or unweighed:
        sentences.append(
            "Run python -m hive_data.migrate check, then apply, from the "
            "hive-comms container, before starting this release")

    gone: list[str] = []
    for table, cause in dropped:
        if cause.how == "adopted":
            sentences.append(
                f"Step {cause.version} ({cause.name}) is recorded as "
                f"adopted, and {table} is gone, so it was removed after "
                "the record was made")
        else:
            sentences.append(
                f"The record has step {cause.version} ({cause.name}) "
                f"applied, and {table} is gone, so it was removed after "
                "its step ran")
        if cause.pending_version is not None:
            sentences.append(
                f"Apply will bring {table} back empty, because step "
                f"{cause.pending_version} ({cause.pending_name}) is still "
                "pending and makes it; if its contents mattered, check "
                "for a backup taken before the removal — a database dump "
                "or a volume snapshot — and restore it from that")
        else:
            gone.append(table)
    if gone:
        # Named, not "a removed table": when one dropped table has a
        # pending maker and another does not, the sentence that says apply
        # runs nothing the record holds belongs to the tables with no
        # pending maker alone, and a sentence naming no table reads
        # against the line before it, which says apply brings one back
        # empty (PR 510 minor, Nagatha).
        named = _said_list(gone)
        sentences.append(
            f"Apply will not bring {named} back, because apply runs "
            "nothing the record already holds")
        sentences.append(
            f"If the contents of {named} mattered, check for a backup "
            "taken before the removal — a database dump or a volume "
            "snapshot — and restore them from that; otherwise re-run the "
            "step that creates each of them: a step written to run twice "
            "can be run again as it ships, and a step of bare CREATEs "
            "needs the table's own statement lifted out of its file, and "
            "the table comes back empty")
    return (" " + ". ".join(sentences) + ".") if sentences else ""


def _said_list(names: list[str]) -> str:
    """Names as a sentence lists them: A, B and C."""
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]
