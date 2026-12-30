"""The outcome-check judgement `verify` makes: what a CHECK allows.

A pure judgement over the definition text PostgreSQL hands back — no
database needed — because the question it answers is whether a 'stopped'
insert would land, and the answer is in the definition string itself. The
database half — weighing only the checks on the outcome column — lives in
test_migrate.py beside the step 28 refusal it serves.
"""

from __future__ import annotations

import pytest

from hive_data import schema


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
])
def test_an_outcome_check_allows_stopped_when_and_only_when_it_lets_it(
        definition, allows):
    assert schema._outcome_check_allows_stopped(definition) is allows