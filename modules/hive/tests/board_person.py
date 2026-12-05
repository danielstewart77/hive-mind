"""Whose board a test that drives the board's operations directly is on.

There is no default person anywhere in the code or in the suite's conftest: a
board operation run with nobody named is refused. A test module that calls the
operations itself says, in the module, whose board it is, and where it also
signs somebody in it names that same person, so the one who seeds and the one
who calls cannot differ without the test saying so.
"""
import pytest

import kanban_data


def fixture(person: str):
    @pytest.fixture(autouse=True)
    def _the_board_is(_isolated_hive_db):
        with kanban_data.acting_as(person):
            yield
    return _the_board_is
