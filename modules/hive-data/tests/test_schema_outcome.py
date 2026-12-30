"""The pattern judgement `verify` falls back to: what a CHECK allows.

A pure judgement over the definition text PostgreSQL hands back — no
database needed — because the question it answers is whether a 'stopped'
insert would land, and the answer is in the definition string itself. It
is the judgement `verify` falls back to when the database cannot weigh a
check against the outcome value alone: the database is asked first, by
evaluating each check's own expression with outcome set to 'stopped'
(PR 501 Nit 2 of the re-review). The database half — weighing only the
checks on the outcome column — lives in test_migrate.py beside the step
28 refusal it serves. The database ask's own edges — a NULL result read
as the answer the database gave, the unweighable shape falling back, a
cancelled probe propagating — are driven here against the driver's
transport, no database needed.
"""

from __future__ import annotations

import asyncio

import asyncpg.exceptions as pg_ex  # the transport's driver
import pytest

from hive_data import schema
from hive_data.errors import StopOutcomeNarrow


@pytest.mark.parametrize("definition, allows", [
    # The narrow check step 17 wrote, as PostgreSQL renders an IN list.
    ("CHECK ((outcome = ANY (ARRAY['ended'::text, 'died'::text])))", False),
    # The widened check step 28 puts in its place.
    ("CHECK ((outcome = ANY (ARRAY['ended'::text, 'died'::text, "
     "'stopped'::text])))", True),
    # A check that allows 'stopped' without allowing everything.
    ("CHECK ((outcome = ANY (ARRAY['ended'::text, 'stopped'::text])))", True),
    # A negated list: 'stopped' is allowed when it is not excluded.
    ("CHECK ((NOT (outcome = ANY (ARRAY['ended'::text, 'died'::text]))))",
     True),
    ("CHECK ((NOT (outcome = ANY (ARRAY['ended'::text, 'died'::text, "
     "'stopped'::text]))))", False),
    # A check with no values in it restricts no outcome.
    ("CHECK (outcome IS NOT NULL)", True),
    # A single excluded value.
    ("CHECK ((outcome <> 'ended'::text))", True),
    # A compound check judged clause by clause (PR 501 Nit 1 of the
    # re-review): a NOT inside one clause does not turn every literal in
    # every clause into an exclusion — the IS NOT NULL clause restricts
    # no value, and the value list is still the narrow one.
    ("CHECK (((outcome IS NOT NULL) AND "
     "(outcome = ANY (ARRAY['ended'::text, 'died'::text]))))", False),
    # A wide check joined with an exclusion of another value: the value
    # clause holds 'stopped', and the <> excludes a value that is not it.
    ("CHECK (((outcome = ANY (ARRAY['ended'::text, 'died'::text, "
     "'stopped'::text])) AND (outcome <> 'exploded'::text)))", True),
    # A branch allowing only NULL refuses every value, 'stopped' included
    # (PR 501 Nit 1 of the re-review, the edges pass' completion): on a
    # NOT NULL outcome column the IS NULL branch is never true.
    ("CHECK ((outcome IS NULL) OR "
     "(outcome = ANY (ARRAY['ended'::text, 'died'::text])))", False),
    # The mirror: NOT of the nullity branch allows, as IS NOT NULL does.
    ("CHECK (NOT (outcome IS NULL))", True),
    # A value that merely holds the word NOT is not a negation of the
    # clause: the value list is the clause's own, and it is the narrow one.
    ("CHECK ((outcome = ANY (ARRAY['NOT'::text, 'ended'::text])))", False),
    # One branch allowing 'stopped' beside one that excludes it: the OR is
    # split and any branch suffices — and read whole instead, the <> in the
    # other branch would turn this branch's 'stopped' into an exclusion,
    # which is the wrong answer (PR 501 Nit 3 of the re-review: the case
    # that tells the OR branch from the clause path).
    ("CHECK ((outcome = ANY (ARRAY['stopped'::text])) OR "
     "(outcome <> 'ended'::text))", True),
    # A value holding the word OR, at the top level: the split skips it
    # inside the literal and the check is one clause refusing 'stopped' —
    # read unquoted, the literal's OR would split the clause into two with
    # no values, which allow everything (PR 501 Nit 3 of the re-review:
    # the case that tells quoted splitting from unquoted).
    ("CHECK ((outcome = 'x OR y'::text))", False),
    # A narrow check naming a second column, spelled the way the operator
    # is written by hand: IS NOT DISTINCT FROM is an equality and its NOT
    # belongs to the operator — read as a negation of the clause it
    # allowed 'stopped' and let the check pass the fallback (PR 501 Nit 5
    # of the re-review). No stored check is rendered this way (PR 501 Nit
    # 8 of the re-review): the database writes the operator as a NOT
    # around IS DISTINCT FROM, and the case below is that shape.
    ("CHECK ((outcome IS NOT DISTINCT FROM 'ended'::text) AND "
     "(stop_key IS NOT NULL))", False),
    # The same narrow check as PostgreSQL renders it (PR 501 Nit 8 of the
    # re-review): `a IS NOT DISTINCT FROM b` is stored as
    # `NOT (a IS DISTINCT FROM b)`, and the NOT recursion reads it to
    # refusing 'stopped' — the shape verify meets on a real database.
    ("CHECK ((NOT (outcome IS DISTINCT FROM 'ended'::text)) AND "
     "(stop_key IS NOT NULL))", False),
    # The mirror: IS DISTINCT FROM negates its equality, as <> does, and
    # allows 'stopped' when it is not the excluded value.
    ("CHECK ((outcome IS DISTINCT FROM 'ended'::text))", True),
    # The shape the database allows and this judgement refuses (PR 501
    # Nit 7 of the re-review): the tautology clause holds no values among
    # them and reads as an exclusion here, while the database weighs the
    # whole check to allowing 'stopped' — which is why the database's
    # answer is the answer in both directions.
    ("CHECK ((outcome IS NOT NULL) AND ('ended' = 'ended'))", False),
    # A clause on a column beside the outcome restricts that column, not
    # the outcome (PR 501 Nit 9 of the re-review): read as an outcome
    # restriction it refused a check whose outcome list allows 'stopped'.
    ("CHECK ((stop_key <> 'stopped'::text) AND "
     "(outcome = ANY (ARRAY['ended'::text, 'died'::text, "
     "'stopped'::text])))", True),
    # The mirror: the outcome list is the narrow one, and the check is
    # refused for the outcome clause, not excused by the other column's.
    ("CHECK ((stop_key <> 'ended'::text) AND "
     "(outcome = ANY (ARRAY['ended'::text, 'died'::text])))", False),
    # A NOT wrapped around the other column's value clause restricts that
    # column alone too (PR 501 Nit 9, the edges pass): inverting the
    # column reading refused a check whose outcome list allows 'stopped'.
    ("CHECK ((NOT (stop_key = 'x'::text)) AND "
     "(outcome = ANY (ARRAY['ended'::text, 'died'::text, "
     "'stopped'::text])))", True),
])
def test_an_outcome_check_allows_stopped_when_and_only_when_it_lets_it(
        definition, allows):
    assert schema._outcome_check_allows_stopped(definition) is allows


async def test_a_null_probe_result_is_read_as_the_allows_the_database_gave():
    """PR 501 Nit 2, the edges pass: a CHECK refuses only FALSE, and the
    probe weighing an expression to NULL for 'stopped' — an OR with a null
    term, a CASE with no else — is the database saying the stopped insert
    lands. None is read as that answer, not as a refusal."""
    import asyncpg.exceptions as pg_ex  # noqa: F401  (transport's driver)

    class NullConnection:
        async def fetchval(self, *args, **kwargs):
            return None

    assert await schema._database_says_allows_stopped(
        NullConnection(), "CHECK ((outcome = 'ended'::text) OR NULL)") is True


async def test_an_unweighable_check_falls_back_instead_of_answering():
    """The shape the fallback exists for: an expression weighing a column
    the probe does not hold is the database refusing to answer this way,
    and None — not a verdict — is what comes back, for the pattern
    judgement to weigh as it always has."""
    import asyncpg.exceptions as pg_ex

    class UnweighableConnection:
        async def fetchval(self, *args, **kwargs):
            raise pg_ex.UndefinedColumnError('column "stop_key" does not exist')

    assert await schema._database_says_allows_stopped(
        UnweighableConnection(),
        "CHECK ((outcome IN ('ended', 'died') AND stop_key IS NOT NULL))"
    ) is None


async def test_a_cancelled_probe_propagates_instead_of_reading_as_an_answer():
    """PR 501 Nit 2, the edges pass: the probe's catch is the unweighable
    shape alone. A cancellation of the probe — a statement timeout, a
    terminate landing on it — is not an answer about the check, and it
    propagates rather than handing the verdict to the pattern judgement,
    which passed the very shapes the ask exists to refuse. The connection
    is the transport: the exception is the driver's own."""
    import asyncpg.exceptions as pg_ex

    class CancelledConnection:
        async def fetchval(self, *args, **kwargs):
            raise pg_ex.QueryCanceledError(
                "canceling statement due to statement timeout")

    with pytest.raises(pg_ex.QueryCanceledError):
        await schema._database_says_allows_stopped(
            CancelledConnection(),
            "CHECK ((outcome IS NOT DISTINCT FROM 'ended'::text))")


async def test_a_probe_error_that_is_neither_unweighable_nor_cancelled_refuses_carrying_the_driver():
    """PR 501 Minor 3: an error weighing the check that is neither the
    unweighable shape nor a cancellation — a cast the outcome value cannot
    take — reached the operator as the driver's own sentence, naming
    neither the outcome check nor step 28. The probe refuses with a
    StopOutcomeNarrow carrying the driver's error instead, and startup is
    refused as it is for any check that refuses a stopped insert."""
    import asyncpg.exceptions as pg_ex  # noqa: F401  (transport's driver)

    class CastingConnection:
        async def fetchval(self, *args, **kwargs):
            raise pg_ex.InvalidTextRepresentationError(
                'invalid input syntax for type integer: "stopped"')

    with pytest.raises(StopOutcomeNarrow) as caught:
        await schema._database_says_allows_stopped(
            CastingConnection(),
            "CHECK ((outcome)::integer > 0)")
    assert "invalid input syntax" in str(caught.value)
    assert "step 28" in str(caught.value)


async def test_a_client_side_cancellation_of_the_probe_propagates_untouched():
    """PR 501 Minor 3: cancels and timeouts still propagate as what they
    are. A client-side cancellation is not a PostgresError, and the
    probe's catch must not reach it: it leaves the function as it came."""
    class CancelledConnection:
        async def fetchval(self, *args, **kwargs):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await schema._database_says_allows_stopped(
            CancelledConnection(),
            "CHECK ((outcome = 'ended'::text))")


@pytest.mark.parametrize("driver_error", [
    pg_ex.ConnectionDoesNotExistError("the server went away mid-statement"),
    pg_ex.AdminShutdownError("the server is shut down"),
    pg_ex.CrashShutdownError("the server crashed"),
    pg_ex.CannotConnectNowError("the database is not accepting connections"),
    pg_ex.DatabaseDroppedError("the database was dropped"),
], ids=["connection-does-not-exist", "admin-shutdown", "crash-shutdown",
        "cannot-connect-now", "database-dropped"])
async def test_a_connection_death_during_the_probe_propagates_rather_than_refusing_a_check(
        driver_error):
    """PR 501 Minor 3, the edges pass: a server gone away under us — a
    restart, an administrative shutdown, a crash, a connection closed
    mid-statement — weighed nothing, and the pool's own taxonomy calls
    these Unreachable. The conversion catch must not swallow them into a
    refusal naming a check and step 28: a service booting inside a restart
    window would be sent to apply a step for a server that is simply down.
    They propagate as what they are."""
    class GoneConnection:
        async def fetchval(self, *args, **kwargs):
            raise driver_error

    with pytest.raises(type(driver_error)):
        await schema._database_says_allows_stopped(
            GoneConnection(),
            "CHECK ((outcome = 'ended'::text))")