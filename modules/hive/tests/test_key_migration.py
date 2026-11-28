"""Moving existing minds onto the proxy key each already holds, and retiring the old keys.

A mind's key is one row in the hive's record, which the gateway and the memory
store are the real applications reading over ASGI against the suite's scratch
Postgres, so "refused" and "accepted" are their own answers to a key. The
proxy is a stand-in that accepts the keys this scenario gives it.
"""
import json

import httpx
import pytest

import configuration_data
import credentials_data
import holder_credentials
import key_migration
import mind_key_files
from hive_site import testing

from .test_replace_mind_key import ADA_ID, ADMIN, BOB_ID, Hive

import asyncio
import sys
from pathlib import Path

NERVOUS = Path(__file__).resolve().parents[3] / "nervous-system"
sys.path.insert(0, str(NERVOUS))

CAROL_ID = "6a1c0000-0000-4000-8000-0000000000c0"
ADA_PROXY, BOB_PROXY = "ada-proxy-key-0123456789", "bob-proxy-key-0123456789"
ADA_COMMS, ADA_LUCENT = "ada-comms-old-0123456789", "ada-lucent-old-0123456789"
BOB_COMMS, BOB_LUCENT = "bob-comms-old-0123456789", "bob-lucent-old-0123456789"
SCHEDULER = "scheduler-key-0123456789"
EDGE_PROXY, EDGE_COMMS = "edge-proxy-key-0123456789", "edge-comms-old-0123456789"
EDGE_ID = "6a1c0000-0000-4000-8000-0000000000e0"
EVERY_VALUE = (ADA_PROXY, BOB_PROXY, ADA_COMMS, ADA_LUCENT, BOB_COMMS, BOB_LUCENT, SCHEDULER)


@pytest.fixture
def old_hive(tmp_path, monkeypatch, builtin_console):
    from comms import server as comms_server, user_access
    from lucent_api.server import create_app
    from hive_data import core

    shared = tmp_path / "hive_mind.env"
    shared.write_text(
        f"PROXY_TOKEN_ADA={ADA_PROXY}\nCOMMS_TOKEN_ADA={ADA_COMMS}\nLUCENT_TOKEN_ADA={ADA_LUCENT}\n"
        f"COMMS_TOKEN_BOB={BOB_COMMS}\nLUCENT_TOKEN_BOB={BOB_LUCENT}\nUNRELATED=keep\n")
    minds_dir = tmp_path / "minds"
    (minds_dir / "bob").mkdir(parents=True)
    (minds_dir / "bob" / "runtime.yaml").write_text(
        f"name: bob\nenv:\n  OPENAI_API_KEY: {BOB_PROXY}\n")
    files = {"hive_mind": shared}
    monkeypatch.setattr(credentials_data, "ENV_FILES", files)
    monkeypatch.setattr(holder_credentials, "ENV_FILES", files)
    monkeypatch.setattr(credentials_data, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(holder_credentials.key_journal, "JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(configuration_data, "HIVE_MIND_MINDS_CONFIG_DIR", minds_dir)
    monkeypatch.setenv("GATEWAY_API_URL", "http://comms.test")
    monkeypatch.setenv("LUCENT_API_URL", "http://lucent.test")
    monkeypatch.setenv("COMMS_ADMIN_BEARER_TOKEN", ADMIN["comms"])

    monkeypatch.setenv("LUCENT_ADMIN_BEARER_TOKEN", ADMIN["lucent"])
    monkeypatch.setenv("INFERENCE_PROXY_URL", "http://proxy.invalid:8899")

    def proxy(request):
        key = request.headers.get("authorization", "").split(" ", 1)[-1]
        return httpx.Response(200 if key in (ADA_PROXY, BOB_PROXY, EDGE_PROXY) else 401, json={"data": []})

    apps = {
        "comms.test": httpx.ASGITransport(app=comms_server.app),
        "lucent.test": httpx.ASGITransport(app=create_app()),
        "proxy.invalid": httpx.MockTransport(proxy),
    }

    class Routed(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return await apps[request.url.host].handle_async_request(request)

    original = httpx.AsyncClient

    class Client(original):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = Routed()
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", Client)

    async def seed():
        for mind_id, name in ((ADA_ID, "ada"), (BOB_ID, "bob"), (CAROL_ID, "carol")):
            await core.upsert_mind(
                mind_id=mind_id, name=name, gateway_url="http://mind.invalid:8420",
                model="m", harness="dsh", registered_at=1.0, last_seen=1.0, owner="daniel")
        for name, comms in (("ada", ADA_COMMS), ("bob", BOB_COMMS)):
            await user_access.put_credential(name, "daniel", comms, role="mind")
        await user_access.put_credential("scheduler", "daniel", SCHEDULER, role="service")

    testing.run(seed())
    return Hive(shared)


async def _carol_already_on_one_key(hive):
    """Carol, made after the one-key change, so only Ada and Bob need moving."""
    from comms import user_access
    key = "carol-one-key-0123456789"
    mind_key_files.write("carol", key)
    await user_access.put_credential("carol", "daniel", key, role="mind")
    return key


async def _answers(hive, key):
    return await hive.status(key)


def _refused(answers):
    return all(code in (401, 403) for code in answers.values())


async def test_moving_a_mind_records_the_proxy_key_it_holds_and_leaves_bob_alone(old_hive):
    moved = await key_migration.move_mind("ada")

    assert moved["mind"] == "ada"
    assert await _answers(old_hive, ADA_PROXY) == {"comms": 200, "lucent": 200}
    # The old per-service values are the ones replaced, so they stop at once.
    answers = await _answers(old_hive, ADA_COMMS)
    assert answers["comms"] in (401, 403) and answers["lucent"] in (401, 403)
    # Bob, untouched, keeps what he had.
    answers = await _answers(old_hive, BOB_COMMS)
    assert answers["comms"] == 200
    # The old lines are kept in their file until retirement; the one line is new.
    # The one key is the mind's own key file, never a line in the shared .env.
    assert mind_key_files.read("ada") == ADA_PROXY
    assert credentials_data._read_env_value(old_hive.env, "MIND_KEY_ADA") is None
    assert credentials_data._read_env_value(old_hive.env, "COMMS_TOKEN_ADA") == ADA_COMMS
    assert not mind_key_files.exists("bob")


async def test_undoing_a_move_puts_the_mind_back_on_its_old_values_and_removes_the_one_key(old_hive):
    await key_migration.move_mind("ada")

    undone = await key_migration.undo_move("ada")

    assert undone["mind"] == "ada"
    assert (await _answers(old_hive, ADA_COMMS))["comms"] == 200
    assert (await _answers(old_hive, ADA_COMMS))["lucent"] == 200
    proxy_key = await _answers(old_hive, ADA_PROXY)
    assert proxy_key["comms"] in (401, 403) and proxy_key["lucent"] in (401, 403)
    assert credentials_data._read_env_value(old_hive.env, "MIND_KEY_ADA") is None
    assert not mind_key_files.exists("ada")
    assert (await _answers(old_hive, BOB_COMMS))["comms"] == 200


async def test_the_report_names_every_holder_and_mind_with_a_state_and_prints_no_value(old_hive):
    await key_migration.move_mind("ada")

    report = await key_migration.account()

    text = json.dumps(report)
    for value in EVERY_VALUE:
        assert value not in text
    states = {m["mind"]: m["state"] for m in report["minds"]}
    assert states == {"ada": "moved", "bob": "not moved", "carol": "not moved"}
    kinds = {h["holder"]: h["kind"]
             for service in report["services"] for h in service["holders"]}
    assert kinds["scheduler"] == "service"
    assert kinds["ada"] == "mind"
    assert {s["service"] for s in report["services"]} == {"comms"}


async def test_the_report_names_a_mind_on_another_machine_and_a_mind_with_no_key_plainly(old_hive):
    report = await key_migration.account()

    carol = next(m for m in report["minds"] if m["mind"] == "carol")
    assert carol["state"] == "not moved"
    assert any("another machine" in p for p in carol["problems"])


async def test_two_minds_with_the_same_proxy_key_are_both_named_and_neither_is_moved(old_hive):
    old_hive.env.write_text(old_hive.env.read_text() + f"PROXY_TOKEN_BOB={ADA_PROXY}\n")

    report = await key_migration.account()

    by_name = {m["mind"]: m for m in report["minds"]}
    assert any("shares its proxy key with bob" in p for p in by_name["ada"]["problems"])
    assert any("shares its proxy key with ada" in p for p in by_name["bob"]["problems"])
    with pytest.raises(holder_credentials.KeyHeldByAnother):
        await key_migration.move_mind("ada")
    assert credentials_data._read_env_value(old_hive.env, "MIND_KEY_ADA") is None


async def test_a_mind_whose_files_hold_two_different_proxy_keys_is_not_moved(old_hive):
    old_hive.env.write_text(old_hive.env.read_text() + f"ADA_PROXY_KEY={BOB_PROXY}\n")

    with pytest.raises(holder_credentials.MintRefused):
        await key_migration.move_mind("ada")

    assert (await _answers(old_hive, ADA_COMMS))["comms"] == 200


async def test_a_mind_with_no_proxy_key_in_any_file_is_refused_the_move(old_hive):
    with pytest.raises(holder_credentials.MintRefused) as refused:
        await key_migration.move_mind("carol")

    assert "another machine" in str(refused.value) or "no proxy key" in str(refused.value)


async def test_retirement_refuses_while_any_mind_is_not_moved_naming_it_and_changes_nothing(old_hive):
    await key_migration.move_mind("ada")

    with pytest.raises(key_migration.RetirementRefused) as refused:
        await key_migration.retire()

    assert any("bob is not moved" in line for line in refused.value.blocking)
    assert credentials_data._read_env_value(old_hive.env, "COMMS_TOKEN_BOB") == BOB_COMMS
    assert (await _answers(old_hive, BOB_COMMS))["comms"] == 200


async def test_retirement_of_the_old_keys_leaves_service_holders_and_moved_minds_working(old_hive, monkeypatch):
    await key_migration.move_mind("ada")
    await key_migration.move_mind("bob")
    await _carol_already_on_one_key(old_hive)
    stack = old_hive.env.parent / "docker-compose.yml"
    stack.write_text("services: {}\n")
    monkeypatch.setattr(configuration_data, "stack_compose_path", lambda: stack)

    result = await key_migration.retire()

    assert result["retired"] is True
    for name in ("COMMS_TOKEN_ADA", "LUCENT_TOKEN_ADA", "COMMS_TOKEN_BOB", "LUCENT_TOKEN_BOB"):
        assert credentials_data._read_env_value(old_hive.env, name) is None
    assert credentials_data._read_env_value(old_hive.env, "UNRELATED") == "keep"
    assert await _answers(old_hive, ADA_PROXY) == {"comms": 200, "lucent": 200}
    assert await _answers(old_hive, BOB_PROXY) == {"comms": 200, "lucent": 200}
    assert (await _answers(old_hive, SCHEDULER))["comms"] == 200
    for old in (ADA_COMMS, BOB_COMMS):
        assert (await _answers(old_hive, old))["comms"] in (401, 403)
    assert "going back a release" in result["warning"]


# ---- who may reach the routes ------------------------------------------------

def test_the_migration_routes_answer_to_an_admin_or_the_operators_bearer_and_to_no_mind(
        builtin_console, monkeypatch):
    from starlette.testclient import TestClient
    import main

    from .mind_key_support import a_mind_with_a_key, a_person_with_a_key

    # The operator's key is an administrator's own, from the one record; a
    # mind's key and a non-administrator's are not it.
    a_person_with_a_key("operator-bearer-0123456789", "operator", admin=True)  # secret-guard: allow
    a_person_with_a_key("a-plain-persons-key-0123456789", "plain", admin=False)  # secret-guard: allow
    a_mind_with_a_key("a-minds-gateway-key-0123456789", "some-mind")  # secret-guard: allow
    seen = []

    async def report():
        seen.append("report")
        return {"minds": [], "services": [], "blocking": [], "ready_to_retire": True,
                "retirement_warning": ""}

    monkeypatch.setattr(key_migration, "account", report)
    admin = builtin_console.admin()
    sloan = builtin_console.settled_user(admin, "sloan", "sloans-own-pass")
    path = "/api/settings/key-migration"

    assert admin.get(path).status_code == 200
    assert sloan.get(path).status_code == 403
    anonymous = TestClient(main.app)
    for bearer in ("a-minds-gateway-key-0123456789", "a-plain-persons-key-0123456789", "wrong", ""):  # secret-guard: allow
        refused = anonymous.get(path, headers={"Authorization": f"Bearer {bearer}"})
        assert refused.status_code in (401, 403), bearer
    assert anonymous.post(path + "/retire", headers={
        "Authorization": "Bearer a-minds-gateway-key-0123456789"}).status_code in (401, 403)  # secret-guard: allow
    assert seen == ["report"]
    ok = anonymous.get(path, headers={"Authorization": "Bearer operator-bearer-0123456789"})  # secret-guard: allow
    assert ok.status_code == 200
    assert seen == ["report", "report"]


async def test_a_mind_cut_off_before_the_move_is_still_cut_off_after_it_and_after_undo(old_hive):
    await holder_credentials._record_revoke("ada")

    await key_migration.move_mind("ada")
    moved = await _answers(old_hive, ADA_PROXY)
    await key_migration.undo_move("ada")
    undone = await _answers(old_hive, ADA_COMMS)

    assert moved["comms"] in (401, 403) and moved["lucent"] in (401, 403)
    assert undone["comms"] in (401, 403) and undone["lucent"] in (401, 403)


async def test_retirement_keeps_a_line_when_the_stack_file_that_might_read_it_cannot_be_read(old_hive):
    await key_migration.move_mind("ada")
    await key_migration.move_mind("bob")
    await _carol_already_on_one_key(old_hive)

    result = await key_migration.retire()

    # No stack file exists in this scenario, so nothing may be deleted on a guess.
    assert result["old_lines_removed"] == []
    assert credentials_data._read_env_value(old_hive.env, "COMMS_TOKEN_ADA") == ADA_COMMS


async def test_the_report_names_a_mind_whose_files_hold_two_different_proxy_keys(old_hive):
    old_hive.env.write_text(old_hive.env.read_text() + f"ADA_PROXY_KEY={BOB_PROXY}\n")

    report = await key_migration.account()

    ada = next(m for m in report["minds"] if m["mind"] == "ada")
    assert ada["state"] == "not moved"
    assert any("different proxy keys" in p for p in ada["problems"])


async def test_a_mind_holding_its_one_key_but_missing_from_the_record_is_not_reported_moved_and_blocks_retirement(old_hive):
    await key_migration.move_mind("ada")
    await holder_credentials._record_remove("ada")

    report = await key_migration.account()

    ada = next(m for m in report["minds"] if m["mind"] == "ada")
    assert ada["state"] == "not moved"
    assert report["ready_to_retire"] is False


async def test_a_revoked_holder_is_reported_revoked_not_live(old_hive):
    await holder_credentials._record_revoke("scheduler")

    report = await key_migration.account()

    comms = next(s for s in report["services"] if s["service"] == "comms")
    assert next(h for h in comms["holders"] if h["holder"] == "scheduler")["live"] is False


async def test_a_move_is_refused_when_an_old_value_the_service_holds_is_in_no_file(old_hive):
    old_hive.env.write_text(f"PROXY_TOKEN_ADA={ADA_PROXY}\nUNRELATED=keep\n")  # the old lines are gone

    with pytest.raises(holder_credentials.MintRefused):
        await key_migration.move_mind("ada")

    assert (await _answers(old_hive, ADA_COMMS))["comms"] == 200


async def _retirable(old_hive, monkeypatch):
    await key_migration.move_mind("ada")
    await key_migration.move_mind("bob")
    await _carol_already_on_one_key(old_hive)
    stack = old_hive.env.parent / "docker-compose.yml"
    stack.write_text("services: {}\n")
    monkeypatch.setattr(configuration_data, "stack_compose_path", lambda: stack)
    return stack


async def test_retirement_keeps_an_old_line_a_compose_file_still_reads_and_removes_the_others(old_hive, monkeypatch):
    stack = await _retirable(old_hive, monkeypatch)
    stack.write_text("services:\n  ada-bot:\n    environment:\n      - MIND_PROACTIVE_TOKEN=${COMMS_TOKEN_ADA}\n")

    result = await key_migration.retire()

    assert credentials_data._read_env_value(old_hive.env, "COMMS_TOKEN_ADA") == ADA_COMMS
    assert credentials_data._read_env_value(old_hive.env, "LUCENT_TOKEN_ADA") is None
    assert credentials_data._read_env_value(old_hive.env, "COMMS_TOKEN_BOB") is None
    assert result["old_lines_kept_because_a_compose_file_reads_them"] == ["hive_mind:COMMS_TOKEN_ADA"]


def test_a_move_and_an_undo_through_the_routes_clear_the_credential_check_cache_and_a_mind_cannot_use_them(
        old_hive, builtin_console, monkeypatch):
    from starlette.testclient import TestClient
    import credential_registry
    import main

    cleared = []
    monkeypatch.setattr(credential_registry, "forget_all", lambda: cleared.append(1))
    monkeypatch.delenv("HIVE_OPERATOR_KEY", raising=False)
    admin = builtin_console.admin()
    base = "/api/settings/key-migration/ada"

    mind_try = TestClient(main.app).post(base + "/move", headers={"Authorization": f"Bearer {ADA_COMMS}"})
    moved = admin.post(base + "/move")
    undone = admin.post(base + "/undo")

    assert mind_try.status_code in (401, 403)
    assert (moved.status_code, undone.status_code) == (200, 200)
    assert len(cleared) == 2
    assert testing.run(_answers(old_hive, ADA_COMMS))["comms"] == 200


async def test_differing_proxy_keys_alone_make_a_mind_not_moved_in_the_report(old_hive):
    old_hive.env.write_text(old_hive.env.read_text() + "ADA_PROXY_KEY=a-third-distinct-key-0123456789\n")

    report = await key_migration.account()

    assert next(m for m in report["minds"] if m["mind"] == "ada")["state"] == "not moved"


async def test_a_mind_cut_off_before_its_move_counts_as_moved_so_retirement_is_not_blocked_by_it(old_hive):
    await holder_credentials._record_revoke("ada")
    await key_migration.move_mind("ada")

    report = await key_migration.account()

    ada = next(m for m in report["minds"] if m["mind"] == "ada")
    assert ada["state"] == "moved"
    assert any("cut off" in p for p in ada["problems"])


async def test_after_retirement_no_mind_can_be_undone_even_where_an_old_line_was_kept(old_hive, monkeypatch):
    stack = await _retirable(old_hive, monkeypatch)
    stack.write_text("services:\n  ada-bot:\n    environment:\n"
                     "      - A=${COMMS_TOKEN_ADA}\n      - B=${LUCENT_TOKEN_ADA}\n")
    await key_migration.retire()

    with pytest.raises(holder_credentials.MintRefused):
        await key_migration.undo_move("ada")

    answers = await _answers(old_hive, ADA_COMMS)
    assert answers["comms"] in (401, 403)


async def test_retirement_closes_undo_even_if_a_step_after_the_marker_fails(old_hive, monkeypatch):
    stack = await _retirable(old_hive, monkeypatch)
    stack.write_text("services:\n  ada-bot:\n    environment:\n"
                     "      - A=${COMMS_TOKEN_ADA}\n      - B=${LUCENT_TOKEN_ADA}\n")

    def failing(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(key_migration, "_line_remove", failing)
    with pytest.raises(OSError):
        await key_migration.retire()

    with pytest.raises(holder_credentials.MintRefused):
        await key_migration.undo_move("ada")




async def _an_edge_mind_with_its_own_settings_file(tmp_path, one_key_line):
    """Mordecai, an edge mind on this host: his own `.env` holds his old gateway
    value and his proxy key, and `one_key_line` is what it says of `MIND_KEY`."""
    from comms import user_access
    from hive_data import core
    own = tmp_path / "mordecai.env"
    own.write_text(f"COMMS_BEARER_TOKEN={EDGE_COMMS}\nMORDECAI_PROXY_KEY={EDGE_PROXY}\n"
                   f"UNRELATED=keep\n{one_key_line}")
    credentials_data.ENV_FILES["mordecai"] = own
    await core.upsert_mind(
        mind_id=EDGE_ID, name="mordecai", gateway_url="http://mind.invalid:8420",
        model="m", harness="dsh", registered_at=1.0, last_seen=1.0, owner="daniel")
    await user_access.put_credential("mordecai", "daniel", EDGE_COMMS, role="mind")
    return own


@pytest.mark.parametrize("one_key_line", ["", "MIND_KEY=\n"], ids=["no line", "an empty line"])
async def test_moving_an_edge_mind_writes_its_one_key_into_its_own_settings_file(
        old_hive, tmp_path, one_key_line):
    own = await _an_edge_mind_with_its_own_settings_file(tmp_path, one_key_line)

    moved = await key_migration.move_mind("mordecai")

    assert moved["mind"] == "mordecai"
    assert credentials_data._read_env_value(own, "MIND_KEY") == EDGE_PROXY
    assert (await _answers(old_hive, EDGE_PROXY))["comms"] == 200
    assert (await _answers(old_hive, EDGE_COMMS))["comms"] in (401, 403)
    # The lines he had are kept: undo and going back a release read them.
    assert credentials_data._read_env_value(own, "COMMS_BEARER_TOKEN") == EDGE_COMMS
    assert credentials_data._read_env_value(own, "UNRELATED") == "keep"
    report = await key_migration.account()
    assert {m["mind"]: m["state"] for m in report["minds"]}["mordecai"] == "moved"


async def test_an_edge_mind_with_an_empty_one_key_line_is_reported_not_moved(old_hive, tmp_path):
    await _an_edge_mind_with_its_own_settings_file(tmp_path, "MIND_KEY=\n")

    report = await key_migration.account()

    row = {m["mind"]: m for m in report["minds"]}["mordecai"]
    assert row["state"] == "not moved" and not row["problems"]
