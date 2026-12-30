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
])
def test_an_outcome_check_allows_stopped_when_and_only_when_it_lets_it(
        definition, allows):
    assert schema._outcome_check_allows_stopped(definition) is allows