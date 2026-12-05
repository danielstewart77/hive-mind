"""Whose design sessions a test that drives `design_data` directly is on.

No default person lives in the code or in the suite's conftest: design
sessions used with nobody named are refused. A test module that calls
`design_data` itself says, in the module, whose they are.
"""
import pytest

import design_data


def fixture(person: str):
    @pytest.fixture(autouse=True)
    def _design_sessions_are(_isolated_hive_db):
        with design_data.acting_as(person):
            yield
    return _design_sessions_are
