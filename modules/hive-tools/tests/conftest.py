"""Shared test fixtures for hive-tools."""

from __future__ import annotations

import os
import sys
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import pytest

# The memory store's own app, in-process: a test of the one record of keys
# drives both services' real route handlers, and the nervous-system folder is
# not on the import path when this suite runs on a bare host. It joins the
# path at its end — the tools' own modules keep their names, and `lucent_api`
# is found as the fallback. Without it the two tests in
# `tests/api/test_one_record_of_keys.py`, and the sign-in key's three-service
# test, cannot run at all, and a test that cannot run protects nothing. As
# the hive module's own conftest does for its src folder.
_NERVOUS_SYSTEM = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "..", "nervous-system"))
if _NERVOUS_SYSTEM not in sys.path:
    sys.path.append(_NERVOUS_SYSTEM)

from tests import scratch  # noqa: E402


@pytest.fixture(scope="session")
def scratch_database():
    """One scratch database for the run, claimed, with the schemas applied.

    Fails rather than skips without a server: a suite that skipped every
    test would read as green while testing nothing.
    """
    if not scratch.ADMIN_DSN:
        pytest.fail(scratch.NO_SERVER)
    with scratch.testclients_on_the_suite_loop():
        database = scratch.run(scratch.ScratchDatabase.create())
        try:
            yield database
        finally:
            scratch.run(database.close())
            scratch.stop_suite_portal()


@pytest.fixture(autouse=True)
def _on_the_scratch_database(scratch_database, monkeypatch):
    """Every test on an emptied scratch database.

    `HIVE_DATABASE_URL` is pointed at it here, whatever this host exports:
    on the machine that runs the service that variable names the live
    database, and a suite that inherited it would edit production and report
    green.
    """
    monkeypatch.setenv("HIVE_DATABASE_URL", scratch_database.dsn)
    scratch.run(scratch_database.reset())
    yield


@pytest.fixture(autouse=True)
def _no_test_reaches_google_or_linkedin_or_anything_off_this_machine(monkeypatch):
    """Every connection that is not to this machine is refused, so a test
    that forgot to stand in for Google's client fails here instead of
    reaching Google with a stand-in sign-in. The scratch database and the
    in-process app are on loopback and are unaffected."""
    import ipaddress
    import socket

    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def refuse_unless_local(address):
        if isinstance(address, tuple) and address:
            host = str(address[0])
            try:
                local = ipaddress.ip_address(host.split("%")[0]).is_loopback
            except ValueError:
                local = host == "localhost"
            if not local:
                raise ConnectionRefusedError(
                    f"the tools suite connects to nothing off this machine: {host}")

    def connect(self, address):
        refuse_unless_local(address)
        return real_connect(self, address)

    def connect_ex(self, address):
        refuse_unless_local(address)
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    yield


@pytest.fixture(autouse=True)
def _a_gated_call_is_not_held_unless_the_test_holds_it(monkeypatch):
    """A gated call is held open for a person's yes, 110 seconds by default.
    A test that makes one without meaning to hold it would sit there; with the
    wait at zero it is refused at once, and the tests that mean to hold a call
    set their own wait."""
    monkeypatch.setenv("HITL_WAIT_SECONDS", "0")
    yield


@pytest.fixture(autouse=True)
def _block_outbound_telegram() -> Generator[None, None, None]:
    """Keep notices inside the test run.

    The tools no longer send an approval announcement themselves: it is
    written onto the request and the mind's own bot says it, so a gated call
    in a test reaches no Telegram. The training launcher still has its own
    notifier — ``training_gpu.notify_owner`` talks to Telegram directly — and
    the launch path arms a watcher holding a reference to it. Emptying the bot
    credentials for the whole run makes that notifier short-circuit at its
    own unconfigured check.
    """
    with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_OWNER_CHAT_ID": ""}):
        yield


@pytest.fixture(autouse=True)
def _no_real_docker_from_the_gpu_arbiter(tmp_path: Path) -> Generator[None, None, None]:
    """Keep the arbiter's side effects off this machine.

    ``training_gpu`` stops the voice containers, evicts Ollama's models and
    writes a journal at a path baked in from the environment. A test that
    reaches the launch path without patching those does all of it for real,
    to the host running the tests. Anything genuinely exercising docker
    patches ``_docker`` or ``trainer_status`` itself and never gets here.
    """
    import tools.training_gpu as training_gpu

    def _refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "training_gpu shelled out to docker during a test; patch _docker "
            "or trainer_status in the test that needs it"
        )

    with patch.object(training_gpu.subprocess, "run", _refuse):
        with patch.object(training_gpu, "JOURNAL_PATH", tmp_path / "gpu_arbitration.json"):
            yield


@pytest.fixture()
def db_conn() -> Generator[scratch.RawSQL, None, None]:
    """Open the store and hand back raw SQL against the same database.

    The operations are module-level and async, so a unit test needs the
    store open. What is yielded reads and writes the database directly, so
    a test can set up a row the operations will see and read back what they
    wrote.
    """
    import store

    scratch.run(store.open())
    try:
        yield scratch.db
    finally:
        scratch.run(store.close())


def pytest_pyfunc_call(pyfuncitem):
    """Run coroutine tests on the suite's loop, without a plugin for it.

    The suite is otherwise synchronous, and one async module is not worth a
    dependency whose default event-loop scoping would then apply to every
    test in the repo. The loop is the one the store's pool belongs to.
    """
    import inspect

    func = pyfuncitem.obj
    if not inspect.iscoroutinefunction(func):
        return None
    kwargs = {
        name: pyfuncitem.funcargs[name]
        for name in pyfuncitem._fixtureinfo.argnames
        if name in pyfuncitem.funcargs
    }
    scratch.run(func(**kwargs))
    return True
