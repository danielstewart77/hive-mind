"""The right to change the hive-wide rules (feature 1166), at the wire.

Every mind reads the rules filed under `shared` into its prompt. A mind an
administrator has given the `change-shared-rules` access adds one, changes
its wording and deletes one; every other mind is refused and the rule is
left as it was. Each change is recorded, and its notice is written with it
for the mind's own bot to say: the memory store sends nothing to Telegram.

Driven over ASGI against this suite's own scratch database, as the other
route suites are. One boundary is stood in for and nothing else: the
embedder.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import pytest
import pytest_asyncio

from hive_data import access_grants

from lucent_api import holder_access as ha
from lucent_api import lucent_memory
from lucent_api.tests.conftest import put_credential, unique
from lucent_api.tests.test_holder_access import _fake_embed

RIGHT = access_grants.CHANGE_SHARED_RULES


@dataclass
class Rules:
    client: httpx.AsyncClient
    granted_id: str
    granted_token: str
    plain_id: str
    plain_token: str
    unresolved: str
    unresolved_token: str
    service_token: str
    granted_name: str
    granted_owner: str

    def h(self, token: str) -> dict:
        return {"Authorization": f"Bearer {token}"}

    async def add(self, token: str, wording: str, **body) -> httpx.Response:
        return await self.client.post(
            "/memory/store", headers=self.h(token),
            json={"content": wording, "data_class": "feedback",
                  "tier": "standing", "source": "always-remember",
                  "mind_id": ha.SHARED, **body})

    async def change(self, token: str, rule: int, **body) -> httpx.Response:
        return await self.client.put(
            f"/memory/{rule}", headers=self.h(token), json=body)

    async def delete(self, token: str, rule: int) -> httpx.Response:
        return await self.client.delete(
            f"/memory/{rule}", headers=self.h(token))


@pytest_asyncio.fixture
async def rules(store, registered_types, monkeypatch):
    owner = unique("daniel")
    granted_id, plain_id = unique("uuid-granted"), unique("uuid-plain")
    tokens = {k: unique(f"{k}-token")
              for k in ("granted", "plain", "unresolved", "service")}
    unresolved = unique("nameless")
    granted_name = unique("skippy")
    await put_credential(granted_name, owner, tokens["granted"],
                         mind_id=granted_id)
    await put_credential(unique("arnold"), unique("sloan"), tokens["plain"],
                         mind_id=plain_id)
    # A mind's key the store cannot resolve to a registered mind.
    await put_credential(unresolved, owner, tokens["unresolved"])
    await put_credential(unique("console"), owner, tokens["service"],
                         role=ha.SERVICE)
    await access_grants.give_access(granted_id, RIGHT)

    monkeypatch.setattr(lucent_memory, "_embed", _fake_embed)

    from lucent_api.server import create_app

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://lucent"
    ) as client:
        yield Rules(client=client, granted_id=granted_id,
                    granted_token=tokens["granted"], plain_id=plain_id,
                    plain_token=tokens["plain"], unresolved=unresolved,
                    unresolved_token=tokens["unresolved"],
                    service_token=tokens["service"],
                    granted_name=granted_name, granted_owner=owner)


async def _rule_row(inspector, rule: int):
    return await inspector.fetchrow(
        'SELECT "content", "mind_id", "tier", "data_class" '
        'FROM memory.memories WHERE "id" = $1', rule)


async def _record(inspector, rule: int) -> list[tuple]:
    rows = await inspector.fetch(
        'SELECT "kind", "mind_id", "before_content", "after_content" '
        'FROM memory.shared_rule_changes WHERE "memory_id" = $1 '
        'ORDER BY "id"', rule)
    return [tuple(r) for r in rows]


@pytest.mark.asyncio
async def test_a_mind_given_the_right_adds_changes_and_deletes_a_shared_rule_and_each_is_recorded(
    rules, inspector
):
    first, second = unique("plan before you build"), unique("plan, then build")

    added = await rules.add(rules.granted_token, first)
    assert added.status_code == 200, added.text
    assert added.json()["stored"] is True
    rule = int(added.json()["id"])
    assert tuple(await _rule_row(inspector, rule)) == (
        first, ha.SHARED, "standing", "feedback")

    changed = await rules.change(rules.granted_token, rule, content=second)
    assert changed.status_code == 200, changed.text
    assert changed.json()["updated"] is True
    assert (await _rule_row(inspector, rule))["content"] == second

    removed = await rules.delete(rules.granted_token, rule)
    assert removed.status_code == 200, removed.text
    assert removed.json()["deleted"] is True
    assert await _rule_row(inspector, rule) is None

    assert await _record(inspector, rule) == [
        ("added", rules.granted_id, None, first),
        ("changed", rules.granted_id, first, second),
        ("deleted", rules.granted_id, second, None),
    ]


@pytest.mark.asyncio
async def test_a_mind_without_the_right_is_refused_all_three_and_the_rule_is_left_as_it_was(
    rules, inspector
):
    wording = unique("a hive-wide rule")
    rule = int((await rules.add(rules.granted_token, wording)).json()["id"])
    planted = unique("a rule nobody approved")

    added = await rules.add(rules.plain_token, planted)
    changed = await rules.change(rules.plain_token, rule,
                                 content=unique("no it is not"))
    removed = await rules.delete(rules.plain_token, rule)

    for answer in (added, changed, removed):
        assert answer.status_code == 403, answer.text
        assert "has not been given the right" in answer.json()["detail"]
    assert await inspector.fetchval(
        'SELECT count(*) FROM memory.memories WHERE "content" = $1',
        planted) == 0
    assert tuple(await _rule_row(inspector, rule)) == (
        wording, ha.SHARED, "standing", "feedback")
    assert await _record(inspector, rule) == [
        ("added", rules.granted_id, None, wording)]


@pytest.mark.asyncio
async def test_a_right_taken_away_is_gone_on_the_minds_very_next_attempt(
    rules, inspector
):
    wording = unique("a rule that outlives the right")
    rule = int((await rules.add(rules.granted_token, wording)).json()["id"])

    await access_grants.take_access_away(rules.granted_id, RIGHT)
    refused = await rules.change(rules.granted_token, rule,
                                 content=unique("one more edit"))
    refused_add = await rules.add(rules.granted_token, unique("one more rule"))

    assert refused.status_code == 403, refused.text
    assert refused_add.status_code == 403, refused_add.text
    assert (await _rule_row(inspector, rule))["content"] == wording

    await access_grants.give_access(rules.granted_id, RIGHT)
    again = await rules.change(rules.granted_token, rule,
                               content=unique("edited once given back"))
    assert again.status_code == 200, again.text
    assert again.json()["updated"] is True


@pytest.mark.asyncio
async def test_a_mind_changes_and_deletes_its_own_standing_rule_without_the_right_and_without_a_record(
    rules, inspector
):
    own = await rules.client.post(
        "/memory/store", headers=rules.h(rules.plain_token),
        json={"content": unique("my own standing rule"),
              "data_class": "feedback", "tier": "standing",
              "source": "always-remember"})
    assert own.status_code == 200, own.text
    rule = int(own.json()["id"])
    assert (await _rule_row(inspector, rule))["mind_id"] == rules.plain_id
    rewritten = unique("my own rule, reworded")

    changed = await rules.change(rules.plain_token, rule, content=rewritten)
    assert changed.status_code == 200, changed.text
    assert (await _rule_row(inspector, rule))["content"] == rewritten
    removed = await rules.delete(rules.plain_token, rule)
    assert removed.status_code == 200, removed.text
    assert await _rule_row(inspector, rule) is None

    assert await _record(inspector, rule) == []


async def _owner_opens_the_bot(inspector, rules) -> None:
    """The granted mind's owner opens that mind's Telegram bot: the chat a
    notice for them is said in."""
    chat = unique("chat")
    await inspector.execute(
        'INSERT INTO core.surface_claims (mind_id, surface, claimed_ref, '
        "claimed_at) VALUES ($1, 'telegram', $2, 0)", rules.granted_id, chat)
    await inspector.execute(
        'INSERT INTO core.surface_accounts (surface, account_ref, username, '
        "linked_at) VALUES ('telegram', $1, $2, 0)", chat, rules.granted_owner)


async def _notices(inspector, rule: int) -> list[tuple]:
    rows = await inspector.fetch(
        'SELECT "announce_state", "announce_text", "announce_error" '
        'FROM memory.shared_rule_changes WHERE "memory_id" = $1 '
        'ORDER BY "id"', rule)
    return [tuple(r) for r in rows]


@pytest.mark.asyncio
async def test_each_change_puts_up_one_notice_for_the_minds_bot_naming_the_rule_and_what_was_done(
    rules, inspector
):
    await _owner_opens_the_bot(inspector, rules)
    first, second = unique("tell him about this"), unique("and about this")
    who = rules.granted_name[:1].upper() + rules.granted_name[1:]

    added = await rules.add(rules.granted_token, first)
    rule = int(added.json()["id"])
    await rules.change(rules.granted_token, rule, content=second)
    await rules.delete(rules.granted_token, rule)

    assert await _notices(inspector, rule) == [
        ("queued", f"{who} added shared standing rule {rule}. "
                   f"It now reads:\n\n{first}", None),
        ("queued", f"{who} changed shared standing rule {rule}. "
                   f"It now reads:\n\n{second}", None),
        ("queued", f"{who} deleted shared standing rule {rule}. "
                   f"It read:\n\n{second}", None),
    ]
    # Waiting for the bot is not a told owner, and the answer says which.
    body = added.json()
    assert body["notice"] == "queued"
    assert "has not been told yet" in body["notice_detail"]
    assert "not_announced" not in body


@pytest.mark.asyncio
async def test_a_mind_whose_owner_has_not_opened_its_bot_is_told_its_owner_was_not_told_and_the_change_stands(
    rules, inspector
):
    wording = unique("changed with no chat to say it in")

    added = await rules.add(rules.granted_token, wording)

    assert added.status_code == 200, added.text
    body = added.json()
    assert body["stored"] is True
    rule = int(body["id"])
    assert (await _rule_row(inspector, rule))["content"] == wording
    state, _text, error = (await _notices(inspector, rule))[0]
    assert state == "failed"
    assert "telegram bot has not been opened by" in error
    assert body["notice"] == "failed"
    assert "could NOT be told" in body["not_announced"]
    assert "telegram bot has not been opened by" in body["not_announced"]


@pytest.mark.asyncio
async def test_a_chat_lookup_that_fails_leaves_the_change_standing_and_says_so_to_the_mind(
    rules, inspector, monkeypatch
):
    from hive_data import broker_ops
    from hive_data.errors import Unreachable

    async def _down(*_a, **_k):
        raise Unreachable("the lookup is down")

    monkeypatch.setattr(broker_ops, "announcement_chat", _down)
    wording = unique("changed while the lookup was down")

    added = await rules.add(rules.granted_token, wording)

    assert added.status_code == 200, added.text
    rule = int(added.json()["id"])
    assert (await _rule_row(inspector, rule))["content"] == wording
    state, _text, error = (await _notices(inspector, rule))[0]
    assert (state, "Unreachable" in error) == ("failed", True)
    assert "could NOT be told" in added.json()["not_announced"]


@pytest.mark.asyncio
async def test_a_shared_rule_keeps_its_kind_tier_and_place_when_a_mind_changes_it(
    rules, inspector
):
    wording = unique("a standing rule that must stay standing")
    rule = int((await rules.add(rules.granted_token, wording)).json()["id"])

    demoted = await rules.change(rules.granted_token, rule,
                                 content=unique("reworded"),
                                 data_class="current-state")
    moved = await rules.change(rules.granted_token, rule,
                               content=unique("taken private"),
                               mind_id=rules.granted_id)

    assert demoted.json()["updated"] is False, demoted.text
    assert moved.json()["updated"] is False, moved.text
    assert tuple(await _rule_row(inspector, rule)) == (
        wording, ha.SHARED, "standing", "feedback")
    assert await _record(inspector, rule) == [
        ("added", rules.granted_id, None, wording)]


@pytest.mark.asyncio
async def test_a_mind_the_store_cannot_resolve_holds_no_right_whatever_its_name_was_given(
    rules, inspector
):
    # A grant filed under the holder's name, not under a resolved id.
    await access_grants.give_access(rules.unresolved, RIGHT)
    planted = unique("a rule from a mind nobody can name")

    refused = await rules.add(rules.unresolved_token, planted)

    assert refused.status_code == 403, refused.text
    assert "could not tell which mind" in refused.json()["detail"]
    assert await inspector.fetchval(
        'SELECT count(*) FROM memory.memories WHERE "content" = $1',
        planted) == 0


@pytest.mark.asyncio
async def test_the_record_is_read_by_a_mind_with_the_right_and_refused_to_one_without(
    rules
):
    wording = unique("a rule whose history is read back")
    rule = int((await rules.add(rules.granted_token, wording)).json()["id"])
    await rules.delete(rules.granted_token, rule)

    mine = await rules.client.get(
        "/memory/shared-changes", headers=rules.h(rules.granted_token),
        params={"memory_id": rule})
    theirs = await rules.client.get(
        "/memory/shared-changes", headers=rules.h(rules.plain_token),
        params={"memory_id": rule})

    assert mine.status_code == 200, mine.text
    assert [(c["kind"], c["before_content"], c["after_content"])
            for c in mine.json()["changes"]] == [
        ("deleted", wording, None), ("added", None, wording)]
    assert theirs.status_code == 403, theirs.text


@pytest.mark.asyncio
async def test_a_new_shared_rule_is_compared_only_with_shared_rules_for_duplicates(
    rules, inspector
):
    """A mind's private memory that reads exactly alike must not swallow the
    addition of a hive-wide rule, nor be named in the answer."""
    wording = unique("identical wording, two owners")
    private = await rules.client.post(
        "/memory/store", headers=rules.h(rules.plain_token),
        json={"content": wording, "data_class": "feedback"})
    assert private.json()["stored"] is True, private.text

    added = await rules.add(rules.granted_token, wording)

    assert added.json().get("stored") is True, added.text
    rule = int(added.json()["id"])
    assert rule != int(private.json()["id"])
    assert (await _rule_row(inspector, rule))["mind_id"] == ha.SHARED


@pytest.mark.asyncio
async def test_a_change_that_alters_nothing_is_neither_recorded_nor_put_up(
    rules, inspector
):
    await _owner_opens_the_bot(inspector, rules)
    wording = unique("a rule sent back unchanged")
    rule = int((await rules.add(rules.granted_token, wording)).json()["id"])

    same = await rules.change(rules.granted_token, rule, content=wording)

    assert same.status_code == 200, same.text
    assert same.json()["updated"] is False
    assert "notice" not in same.json()
    assert await _record(inspector, rule) == [
        ("added", rules.granted_id, None, wording)]

    tagged = await rules.change(rules.granted_token, rule, tags="planning")
    assert tagged.json()["updated"] is True, tagged.text
    notices = await _notices(inspector, rule)
    assert len(notices) == 2
    assert f"changed the tags of shared standing rule {rule}" in notices[1][1]
