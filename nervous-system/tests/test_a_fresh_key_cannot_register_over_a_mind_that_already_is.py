"""A fresh key cannot register over a mind that already is.

Review 887, C2, reproduced on a scratch database. A mind's key that has never
registered used to be accepted when it matched either the `mind_id` or the
`name` it posted, so a fresh key could take another mind's name as its
`mind_id` — or another mind's `mind_id` as its name — and be given a row that
answered a lookup meant for the victim: the victim appeared in the attacker's
listing, and the attacker spoke as the victim. `get_mind_by_id_or_name`
resolves a value against either field of every row, so either cross leaves
two rows answering one lookup. Driven through the real registration route:
the refusal, the registry and the listing are the route's own answers.
"""
from __future__ import annotations

import asyncio
import importlib

import pytest
from fastapi.testclient import TestClient

from comms import user_access
from comms_broker_pg import (  # noqa: F401 - fixtures
    admin_person_key, broker_db, fetch, put_credential_row, put_mind,
    scratch_dsn,
)

ADA = "11111111-1111-4111-8111-111111111111"
KIDBOX_KEY = "kidbox-key-for-registration-tests"  # secret-guard: allow
FRESH_KEY = "fresh-key-for-registration-tests"  # secret-guard: allow
FRESH = "66666666-6666-4666-8666-666666666666"


@pytest.fixture
def gateway(monkeypatch, broker_db):
    from comms import server

    async def seed():
        # Daniel's Ada: a uuid identity and the name `ada`, owned by daniel.
        await put_mind(ADA, "ada", owner="daniel")
        # A fresh key of owner `kid` with no row yet — how every new box
        # starts.
        await put_credential_row("kidbox", "kid", user_access.MIND,
                                 user_access.digest(KIDBOX_KEY))

    admin_person_key("admin-bearer-887")
    importlib.reload(server)
    with TestClient(server.app) as http:
        http.portal.call(seed)
        yield http


def _as(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def _register(http, key: str, body: dict):
    payload = {"gateway_url": "http://attacker.invalid:8420",
               "model": "sonnet", "harness": "claude_cli", **body}
    return http.post("/broker/minds", headers=_as(key), json=payload)


def test_a_fresh_key_cannot_take_another_minds_name_as_its_mind_id(gateway):
    http = gateway
    refused = _register(http, KIDBOX_KEY,
                        {"mind_id": "ada", "name": "kidbox"})
    assert refused.status_code == 403, refused.text

    # No row of the attacker's under the victim's name, and the victim's own
    # row is the only one a lookup for `ada` can mean.
    rows = asyncio.run(fetch(
        "SELECT mind_id, name, owner FROM core.minds "
        "WHERE name = 'ada' OR mind_id = 'ada' OR owner = 'kid'"))
    assert [(row["mind_id"], row["name"], row["owner"]) for row in rows] == [
        (ADA, "ada", "daniel")]

    # The attacker's listing holds no `ada`, and the victim does not answer
    # to the attacker's key.
    listed = http.get("/broker/minds", headers=_as(KIDBOX_KEY)).json()
    assert all(row.get("name") != "ada" for row in listed)


def test_a_fresh_key_cannot_take_another_minds_mind_id_as_its_name(gateway):
    """The ask has to reach the registry scan to protect it, and the scan is
    what the review's fix lives in. A body whose `mind_id` is neither the
    key's own nor a row's is refused by the generic "may only register
    itself" check before the scan is ever consulted, so the test stayed
    green with the scan's second cross removed (review 887, C2; Bilby).
    Asking for the key's own holder as the `mind_id` gets past that check —
    the id slot is the key's own — and puts the victim's `mind_id` in the
    `name` slot, where only the scan can catch it: a row carrying the
    victim's id as its name would leave two rows answering one lookup."""
    http = gateway
    refused = _register(http, KIDBOX_KEY,
                        {"mind_id": "kidbox", "name": ADA})
    assert refused.status_code == 403, refused.text
    rows = asyncio.run(fetch(
        "SELECT count(*) AS n FROM core.minds WHERE owner = 'kid'"))
    assert rows[0]["n"] == 0

    # And the victim's identity still answers to one row only.
    rows = asyncio.run(fetch(
        "SELECT mind_id, name FROM core.minds "
        "WHERE mind_id = $1 OR name = $1 OR mind_id = 'ada' OR name = 'ada'",
        ADA))
    assert [(row["mind_id"], row["name"]) for row in rows] == [(ADA, "ada")]


def test_a_fresh_key_cannot_take_a_mixed_case_mind_id_as_its_name(gateway):
    """Review 887, N8: the scan's last cross — an asked `name` that is
    another row's `mind_id` — weighs cases alike, because the lookup it
    protects does. A row whose `mind_id` carries capitals is stored as given,
    and `get_mind_by_id_or_name` answers a lookup for it exactly on the id
    and case-insensitively on the name: a second row named after that id in
    lower case would answer the mixed-case lookup too, and the dispatch the
    lookup meant for the victim could land on the second row's address. The
    registration is refused, and the victim's identity still answers to one
    row."""
    http = gateway

    async def seed_victim():
        # A mind whose id carries capitals, as an administrator-made mind's
        # is stored: the registration route keeps the id as given.
        await put_mind("Skippy-887-identity", "skippy", owner="daniel")

    http.portal.call(seed_victim)
    refused = _register(http, KIDBOX_KEY,
                        {"mind_id": "kidbox", "name": "skippy-887-identity"})
    assert refused.status_code == 403, refused.text

    rows = asyncio.run(fetch(
        "SELECT count(*) AS n FROM core.minds WHERE owner = 'kid'"))
    assert rows[0]["n"] == 0

    # The victim's identity still answers to one row only, in either case.
    rows = asyncio.run(fetch(
        "SELECT mind_id, name FROM core.minds "
        "WHERE mind_id = 'Skippy-887-identity' "
        "OR lower(name) = lower('skippy-887-identity')"))
    assert [(row["mind_id"], row["name"]) for row in rows] == [
        ("Skippy-887-identity", "skippy")]


def test_a_fresh_key_cannot_take_another_minds_mind_id_in_another_case(gateway):
    """Review 887, nit: the takeover check matched `mind_id` case-sensitively,
    so a fresh key could be given a second row a case away from a victim's,
    answering a lookup meant for it."""
    http = gateway
    refused = _register(http, KIDBOX_KEY,
                        {"mind_id": ADA.upper(), "name": "kidbox"})
    assert refused.status_code == 403, refused.text
    rows = asyncio.run(fetch(
        "SELECT count(*) AS n FROM core.minds WHERE owner = 'kid'"))
    assert rows[0]["n"] == 0


def test_a_fresh_key_still_registers_itself(gateway):
    """The fix holds the line at another mind's identity: a key registering
    its own new row under its own name still lands."""
    http = gateway

    async def mint():
        await put_credential_row("fresh", "daniel", user_access.MIND,
                                 user_access.digest(FRESH_KEY))

    http.portal.call(mint)
    accepted = _register(http, FRESH_KEY,
                         {"mind_id": FRESH, "name": "fresh",
                          "gateway_url": "http://fresh.invalid:8420"})
    assert accepted.status_code == 200, accepted.text
    rows = asyncio.run(fetch(
        "SELECT name FROM core.minds WHERE mind_id = $1", FRESH))
    assert [row["name"] for row in rows] == ["fresh"]