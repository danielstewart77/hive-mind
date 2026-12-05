"""The mounts check: which minds on a machine can read a secret that is not their own.

The check is imported and run for real over compose files the test writes in a
temporary install; the install's own renderer and the tracked example mind are
run through it too, so what a new mind is made with is held to the same rule.
Nothing here touches a real install or a real container.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path

import pytest
import yaml

from installer import compose
from tests.unit.installer_helpers import a_host, answers, installer_at

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "mind_mounts", REPO / "tools/stateless/mind_mounts/mind_mounts.py")
mind_mounts = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mind_mounts)

ADMIN = "the-gateway-admin-value"


@pytest.fixture(autouse=True)
def _no_ambient(monkeypatch):
    for name in ("HOST_PROJECT_DIR", "HOST_DEV_DIR", "HOST_KEY_DIR", "HOST_CODE_DIR",
                 "HIVE_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)


def _install(tmp_path: Path, minds=("ada", "bea")) -> Path:
    """An install folder: a settings file, a shared keyring, two minds, a key
    folder for each, and a clean clone of the code."""
    root = tmp_path / "install"
    (root / "data" / "keyring").mkdir(parents=True)
    (root / ".env").write_text(f"COMMS_ADMIN_BEARER_TOKEN={ADMIN}\n")
    (root / "repos" / "hive-mind").mkdir(parents=True)
    for name in minds:
        (root / "minds" / name / "container").mkdir(parents=True)
        (root / "minds" / name / "runtime.yaml").write_text(f"name: {name}\nmind_id: id-{name}\n")
        (root / "keys" / name).mkdir(parents=True)
    return root


def _fragment(root: Path, name: str, volumes: list[str], environment=(), image_hidden=True) -> Path:
    path = root / "minds" / name / "container" / "compose.yaml"
    # The empty mount over the image's copy of the tools' source is on every mind
    # here, so the tests that are about something else are not about that.
    path.write_text(yaml.safe_dump({"services": {name: {
        "environment": [f"MIND_NAME={name}", f"MIND_ID=id-{name}",
                        "MIND_KEY_FILE=/run/mind-key/key", *environment],
        "volumes": volumes,
        **({"tmpfs": ["/usr/src/app/modules/hive-tools:size=1k,mode=0"]} if image_hidden else {}),
    }}}, sort_keys=False))
    return path


def _own(root: Path, name: str) -> list[str]:
    return [f"{root}/minds/{name}:/usr/src/app/minds/{name}:rw",
            f"{root}/minds/{name}/container:/usr/src/app/minds/{name}/container:ro",
            f"{root}/keys/{name}:/run/mind-key:ro"]


def _check(root: Path, *extra: str, capsys) -> tuple[int, dict]:
    code = mind_mounts.main(["check", "--root", str(root), *extra])
    return code, json.loads(capsys.readouterr().out)


def test_a_mind_that_mounts_the_install_folder_or_is_handed_the_admin_credential_is_named_and_the_check_fails(
        tmp_path, capsys):
    root = _install(tmp_path)
    _fragment(root, "ada", [f"{root}:/usr/src/app:rw", *_own(root, "ada")])
    _fragment(root, "bea", _own(root, "bea"),
              environment=[f"COMMS_ADMIN_BEARER_TOKEN={ADMIN}"])

    code, report = _check(root, "--operators", "nobody", capsys=capsys)

    assert code == 1 and report["ok"] is False
    by_mind = {}
    for found in report["findings"]:
        by_mind.setdefault(found["mind"], []).append(found)
    assert set(by_mind) == {"ada", "bea"}
    ada = by_mind["ada"][0]
    assert ada["kind"] == "mount" and ada["line"] and f"{root}:/usr/src/app:rw" in ada["entry"]
    assert any("settings file" in r for r in ada["reasons"])
    assert any("another mind's folder" in r for r in ada["reasons"])
    bea = by_mind["bea"][0]
    assert bea["kind"] == "environment" and bea["entry"] == "COMMS_ADMIN_BEARER_TOKEN"
    assert ADMIN not in json.dumps(report)


def test_a_mind_that_mounts_only_its_own_folder_and_key_folder_passes(tmp_path, capsys):
    root = _install(tmp_path)
    _fragment(root, "ada", _own(root, "ada"))
    _fragment(root, "bea", _own(root, "bea"))

    code, report = _check(root, "--operators", "nobody", capsys=capsys)

    assert code == 0 and report["findings"] == []
    assert report["checked"] == ["ada", "bea"]


def test_a_mind_with_the_operator_role_is_never_listed_and_the_role_is_read_from_the_mind_id(
        tmp_path, capsys):
    root = _install(tmp_path)
    _fragment(root, "ada", [f"{root}:/usr/src/app:rw", *_own(root, "ada")],
              environment=["SOME_API_KEY=a-credential-an-operator-may-hold"])
    _fragment(root, "bea", [f"{root}:/usr/src/app:rw", *_own(root, "bea")])

    code, report = _check(root, "--operators", "id-ada", capsys=capsys)

    assert report["operators"] == ["ada"]
    assert {f["mind"] for f in report["findings"]} == {"bea"} and code == 1


def test_a_settings_file_hidden_inside_the_code_mount_is_not_reached_but_an_unhidden_one_is(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    code_dir = tmp_path / "clone"
    (code_dir / "minds").mkdir(parents=True)
    (code_dir / ".env").write_text("X=1\n")
    secret = ["--secret", str(code_dir / ".env")]

    _fragment(root, "ada", [f"{code_dir}:/usr/src/app:ro", *_own(root, "ada")])
    code, report = _check(root, *secret, "--operators", "nobody", capsys=capsys)
    assert code == 1 and any("settings file" in r for f in report["findings"] for r in f["reasons"])

    _fragment(root, "ada", [f"{code_dir}:/usr/src/app:ro", *_own(root, "ada"),
                            "/dev/null:/usr/src/app/.env:ro"])
    code, report = _check(root, *secret, "--operators", "nobody", capsys=capsys)
    assert code == 0, report


def test_a_mount_the_check_cannot_place_is_a_finding_not_a_pass(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _fragment(root, "ada", ["${SOMEWHERE_UNSET}:/usr/src/app:ro", *_own(root, "ada")])

    code, report = _check(root, "--operators", "nobody", capsys=capsys)

    assert code == 1
    assert any("cannot work out" in r for f in report["findings"] for r in f["reasons"])


def test_it_stops_rather_than_guess_when_it_cannot_tell_who_is_an_operator(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _fragment(root, "ada", _own(root, "ada"))

    code = mind_mounts.main(["check", "--root", str(root)])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and out["kind"] == "Stop" and "operator" in out["error"]


def test_the_container_the_installer_makes_for_a_mind_without_the_operator_role_passes(tmp_path, capsys):
    inst = installer_at(tmp_path, answers(pieces=["console", "tools", "telegram"],
                                          telegram_token="t"), a_host())
    home = inst.home
    rendered = compose.render(home, {**inst.answers, **inst.typed}, inst.host)
    compose.prepare_mounts(rendered)
    (home.root / ".env").write_text(f"COMMS_ADMIN_BEARER_TOKEN={ADMIN}\n")
    (home.minds / "wren").mkdir(parents=True, exist_ok=True)
    (home.minds / "wren" / "runtime.yaml").write_text("name: wren\n")
    stack = tmp_path / "stack.json"
    stack.write_text(json.dumps(rendered.compose))

    code, report = _check(home.root, "--compose", str(stack), "--operators", "nobody",
                          capsys=capsys)

    assert report["checked"] == ["wren"]
    assert code == 0 and report["findings"] == [], report["findings"]


def test_the_tracked_example_mind_passes_where_the_whole_checkout_mount_it_replaced_did_not(
        tmp_path, capsys, monkeypatch):
    root = _install(tmp_path, minds=("example",))
    code_dir = root / "repos" / "hive-mind"
    (code_dir / "minds" / "example").mkdir(parents=True)
    monkeypatch.setenv("HOST_PROJECT_DIR", str(root))
    monkeypatch.setenv("HOST_KEY_DIR", str(root / "keys"))
    monkeypatch.setenv("HOST_CODE_DIR", str(code_dir))
    monkeypatch.setenv("HOST_DSH_DIR", str(root / "dsh"))
    template = root / "minds" / "example" / "container" / "compose.yaml"
    template.write_text((REPO / "minds/example/container/compose.yaml").read_text())

    code, report = _check(root, "--compose", str(template), "--operators", "nobody", capsys=capsys)
    assert code == 0 and report["findings"] == [], report["findings"]

    old = template.read_text().replace(
        "${HOST_CODE_DIR:?set HOST_CODE_DIR to a clean clone of the repository}:/usr/src/app:ro",
        "${HOST_PROJECT_DIR:-.}:/usr/src/app:rw")
    assert old != template.read_text()
    template.write_text(old)
    code, report = _check(root, "--compose", str(template), "--operators", "nobody", capsys=capsys)
    assert code == 1 and report["findings"]


async def test_the_operator_role_is_read_from_the_hive_database(tmp_path, capsys, monkeypatch):
    hive_data = pytest.importorskip("hive_data")
    pytest.importorskip("asyncpg")
    admin_dsn = os.environ.get("HIVE_DATA_TEST_ADMIN_DSN", "").strip()
    if not admin_dsn:
        pytest.skip("HIVE_DATA_TEST_ADMIN_DSN is unset")
    import asyncio

    from hive_data import migrate, roles
    from hive_data.testing import claimed_database

    root = _install(tmp_path)
    _fragment(root, "ada", [f"{root}:/usr/src/app:rw", *_own(root, "ada")])
    _fragment(root, "bea", [f"{root}:/usr/src/app:rw", *_own(root, "bea")])
    async with claimed_database(admin_dsn, "staff_ledger_test_") as dsn:
        await migrate.apply(dsn)
        monkeypatch.setenv("HIVE_DATABASE_URL", dsn)
        await hive_data.connect(verify=False)
        try:
            await roles.create_role("Operator", slug="operator")
            role = await roles.role_by_slug("operator")
            await roles.set_mind_roles("id-ada", [role["id"]])
            await roles.set_mind_roles("id-bea", [])
        finally:
            await hive_data.close()

        code = await asyncio.to_thread(mind_mounts.main, ["check", "--root", str(root)])
        report = json.loads(capsys.readouterr().out)

    assert report["operators"] == ["ada"]
    assert {f["mind"] for f in report["findings"]} == {"bea"} and code == 1


def _reasons(report: dict) -> str:
    return " | ".join(r for f in report["findings"] for r in f["reasons"]) + " | " + \
        " | ".join(f["entry"] for f in report["findings"])


def test_each_way_of_reaching_a_secret_is_named_by_the_check(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    sets = {
        "another mind's key folder": [f"{root}/keys/bea:/k:ro", *_own(root, "ada")],
        "the whole key root": [f"{root}/keys:/k:ro", *_own(root, "ada")],
        "the shared keyring": [f"{root}/data:/d:rw", *_own(root, "ada")],
        "the Docker socket": ["/var/run/docker.sock:/var/run/docker.sock", *_own(root, "ada")],
        "a session_token": [f"{root}/minds/ada/session_token:/t:ro", *_own(root, "ada")],
        "a long-form bind": [{"type": "bind", "source": str(root), "target": "/usr/src/app"}],
    }
    for label, volumes in sets.items():
        _fragment(root, "ada", volumes)
        code, report = _check(root, "--operators", "nobody", capsys=capsys)
        assert code == 1 and report["findings"], label
    # A tmpfs on a folder hides it; the same tmpfs on a parent does not.
    masks = ["/dev/null:/usr/src/app/.env:ro"]
    for tmpfs, clean in ((["/usr/src/app/minds/bea", "/usr/src/app/data", "/usr/src/app/keys"], True),
                         (["/usr"], False)):
        path = _fragment(root, "ada", [f"{root}:/usr/src/app:ro", *masks, *_own(root, "ada")])
        doc = yaml.safe_load(path.read_text())
        doc["services"]["ada"]["tmpfs"] = tmpfs
        path.write_text(yaml.safe_dump(doc))
        code, report = _check(root, "--operators", "nobody", capsys=capsys)
        assert (code == 0) is clean, report["findings"]


def test_env_file_and_a_dict_environment_with_a_passed_through_credential_are_named(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _fragment(root, "ada", _own(root, "ada"))
    doc = yaml.safe_load(path.read_text())
    doc["services"]["ada"]["env_file"] = [".env"]
    doc["services"]["ada"]["environment"] = {"MIND_NAME": "ada", "MIND_KEY_FILE": "/run/mind-key/key",
                                             "GATEWAY_TOKEN": None, "EMPTY_TOKEN": ""}
    path.write_text(yaml.safe_dump(doc))

    code, report = _check(root, "--operators", "nobody", capsys=capsys)

    entries = {f["entry"] for f in report["findings"]}
    assert code == 1 and entries == {"env_file", "GATEWAY_TOKEN"}, entries


def test_an_override_file_that_only_adds_a_mount_to_a_minds_service_is_checked(tmp_path, capsys) -> None:
    root = tmp_path / "install"
    (root / "minds" / "ada").mkdir(parents=True)
    (root / ".env").write_text("X=1\n")
    override = tmp_path / "override.yaml"
    override.write_text(f"services:\n  ada:\n    volumes:\n      - {root}:/x:rw\n")
    code, report = _check(root, "--compose", str(override), "--operators", "nobody", capsys=capsys)
    assert code == 1
    assert report["checked"] == ["ada"]
    assert report["findings"] and report["findings"][0]["mind"] == "ada"


# --- what an operator runs is not writable by a mind without the operator role (story 939) ---

def _operator_things(root: Path) -> None:
    """What an operator runs, as it is in a checkout, and the edge repository beside it."""
    for folder in ("scripts", "installer", "modules/hive-tools", "tools/stateless/mind_mounts",
                   ".git", "minds/skippy"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / "docker-compose.yml").write_text("services: {}\n")
    for name in TOP_FOUR:
        (root / name).write_text("")
    (root / ".git" / "config").write_text("[core]\n")
    (root.parent / "hive-edge-minds").mkdir(exist_ok=True)
    (root / "minds" / "skippy" / "runtime.yaml").write_text("name: skippy\nmind_id: id-skippy\n")


TOP_FOUR = ("compose.yaml", "compose.yml", "compose.override.yml", "compose.override.yaml")
OVER = ("scripts", "installer", "docker-compose.yml", *TOP_FOUR, "tools/stateless/mind_mounts", ".git",
        "minds/skippy", "modules/hive-tools", "minds/ada/container")


def _writes(root: Path, name: str, *extra: str) -> list[str]:
    return [f"{root}:/usr/src/app:rw", f"{root.parent}:/mnt/dev:rw", *_own(root, name), *extra]


def _overlaid(root: Path, *which: str) -> list[str]:
    """Each thing laid over read-only on every way in: through the checkout's own mount and
    through the dev folder, which holds the checkout too."""
    out = []
    for rel in which:
        if rel == "hive-edge-minds":
            out.append(f"{root.parent}/{rel}:/mnt/dev/{rel}:ro")
        else:
            out += [f"{root}/{rel}:/usr/src/app/{rel}:ro",
                    f"{root}/{rel}:/mnt/dev/{root.name}/{rel}:ro"]
    return out


def _own_mounts(root: Path, *which: str) -> list[str]:
    """Every folder above each protected path is a mount of its own, on every way in (the
    checkout's mount and the dev folder's), so none can be renamed from inside."""
    out: list[str] = [f"{root}:/mnt/dev/{root.name}:rw"]
    for rel in which:
        if rel == "hive-edge-minds":
            continue
        parts = rel.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            for entry in (f"{root}/{sub}:/usr/src/app/{sub}:rw",
                          f"{root}/{sub}:/mnt/dev/{root.name}/{sub}:rw"):
                if entry not in out:
                    out.append(entry)
    return out


def _named(report) -> set[str]:
    return {r.split(" reaches ")[1].split(",")[0].rsplit("/", 1)[-1]
            for f in report["findings"] for r in f["reasons"] if "an operator runs or trusts" in r}


def test_a_mind_without_the_operator_role_that_writes_the_checkout_and_dev_folder_is_named_for_each_thing_an_operator_runs(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _writes(root, "ada"))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    reached = [r for f in report["findings"] for r in f["reasons"] if "an operator runs or trusts" in r]
    assert code == 1
    for thing in ("scripts", "installer", "docker-compose.yml", "mind_mounts", ".git",
                  "minds/skippy", "hive-edge-minds", "container"):
        assert any(thing in r for r in reached), thing


def test_a_mind_that_mounts_the_git_folder_writable_is_named_for_the_whole_folder_not_its_hooks_or_settings(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    # Everything else is laid over read-only, so only the Git folder can be named.
    others = tuple(o for o in OVER if o != ".git")
    _fragment(root, "ada", _writes(root, "ada", *_overlaid(root, *others, "hive-edge-minds"),
                                   *_own_mounts(root, *others)))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    reached = [r for f in report["findings"] for r in f["reasons"] if "an operator runs or trusts" in r]
    assert code == 1
    assert any(r.split(" reaches ")[1].split(",")[0] == str(root / ".git") for r in reached), reached
    assert not any("/.git/" in r for r in reached), reached


def test_the_same_mind_passes_once_each_of_those_is_laid_over_read_only_and_keeps_its_write_access(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _writes(root, "ada", *_overlaid(root, *OVER, "hive-edge-minds"),
                                   *_own_mounts(root, *OVER)))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    assert not any("an operator runs or trusts" in r for f in report["findings"] for r in f["reasons"]), \
        report["findings"]


def test_one_thing_left_without_its_overlay_is_named_and_nothing_else_is(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    left_out = [o for o in OVER if o != "installer"]

    _fragment(root, "ada", _writes(root, "ada", *_overlaid(root, *left_out, "hive-edge-minds"),
                                   *_own_mounts(root, *OVER)))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    assert _named(report) == {"installer"}


def test_a_writable_mount_inside_what_an_operator_runs_is_named_even_with_an_overlay_above_it(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _writes(root, "ada", *_overlaid(root, *OVER, "hive-edge-minds"),
                                   f"{root}/scripts:/work/scripts:rw"))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    assert any("scripts" in r and "must be read-only" in r
               for f in report["findings"] for r in f["reasons"])


def test_a_mind_with_the_operator_role_is_not_held_to_the_list(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _writes(root, "ada"))

    code, report = _check(root, "--operators", "id-ada", capsys=capsys)

    assert not any("an operator runs or trusts" in r for f in report["findings"] for r in f["reasons"])


def test_a_mind_run_privileged_or_in_the_hosts_process_space_is_named(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _fragment(root, "ada", _own(root, "ada"))
    doc = yaml.safe_load(path.read_text())
    doc["services"]["ada"].update({"privileged": True, "pid": "host", "cap_add": ["SYS_ADMIN"]})
    path.write_text(yaml.safe_dump(doc))

    code, report = _check(root, "--operators", "nobody", capsys=capsys)

    assert {f["entry"] for f in report["findings"] if f["kind"] == "privilege"} == {"privileged", "pid", "cap_add"}


def test_a_volume_two_ordinary_minds_can_both_write_is_named(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    for name in ("ada", "bea"):
        _fragment(root, name, _own(root, name) + ["codex-global:/home/hivemind/.npm-global"])

    code, report = _check(root, "--operators", "nobody", capsys=capsys)

    assert any("codex-global" in f["entry"] and "one can change what another runs" in f["reasons"][0]
               for f in report["findings"])


def test_protect_adds_the_overlays_to_a_writable_mind_changes_nothing_else_and_leaves_a_dry_run_alone(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada"), environment=["KEEP=1"])
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()
    before = path.read_text()

    code = mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy"])
    dry = json.loads(capsys.readouterr().out)
    assert code == 0 and path.read_text() == before
    assert dry["changes"][0]["added"]

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()
    after = yaml.safe_load(path.read_text())["services"]["ada"]
    assert f"{root}:/usr/src/app:rw" in after["volumes"] and f"{root.parent}:/mnt/dev:rw" in after["volumes"]
    assert "KEEP=1" in after["environment"]
    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)
    assert not any("an operator runs or trusts" in r for f in report["findings"] for r in f["reasons"]), \
        report["findings"]


def test_protect_does_not_mount_a_path_that_is_not_there(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    (root / "scripts").mkdir()
    path = _fragment(root, "ada", _writes(root, "ada"))

    mind_mounts.main(["protect", "--root", str(root), "--operators", "nobody", "--write"])
    capsys.readouterr()

    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert any(v.endswith("/usr/src/app/scripts:ro") for v in volumes)
    assert not any("installer" in v for v in volumes)


def test_the_console_list_and_the_checker_list_name_the_same_paths():
    import re as _re
    source = (Path(__file__).resolve().parents[2] / "modules" / "hive" / "src" / "mind_mounts.py").read_text()
    namespace: dict = {}
    for name in ("PROTECTED_IN_CHECKOUT", "PROTECTED_IN_DEV"):
        text = _re.search(rf"^{name} = (\(.*?\n?\))\n", source, _re.S | _re.M).group(1)
        namespace[name] = eval(text)
    assert namespace["PROTECTED_IN_CHECKOUT"] == tuple(p for p, _ in mind_mounts.PROTECTED_IN_CHECKOUT)
    assert namespace["PROTECTED_IN_DEV"] == tuple(p for p, _ in mind_mounts.PROTECTED_IN_DEV)


# --- no administrator credential in any container file (story 938) ------------------

def test_a_mind_handed_the_administrator_credential_is_named_even_with_the_operator_role(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _fragment(root, "ada", _own(root, "ada"), environment=[f"COMMS_ADMIN_BEARER_TOKEN={ADMIN}"])

    code, report = _check(root, "--operators", "id-ada", capsys=capsys)

    assert code == 1 and report["operators"] == ["ada"]
    assert [f["entry"] for f in report["findings"]] == ["COMMS_ADMIN_BEARER_TOKEN"]
    assert "administrator credential" in report["findings"][0]["reasons"][0]
    assert ADMIN not in json.dumps(report)


def test_drop_admin_removes_only_the_administrator_line_and_the_file_still_parses(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    path = _fragment(root, "ada", _own(root, "ada"),
                     environment=["COMMS_ADMIN_BEARER_TOKEN=${COMMS_ADMIN_BEARER_TOKEN}", "KEEP=1"])
    _fragment(root, "bea", _own(root, "bea"))
    before = path.read_text()

    code = mind_mounts.main(["drop-admin", "--root", str(root)])
    dry = json.loads(capsys.readouterr().out)
    assert code == 0 and path.read_text() == before          # a dry run writes nothing
    assert dry["changes"][0]["removed"] == ["COMMS_ADMIN_BEARER_TOKEN"]

    mind_mounts.main(["drop-admin", "--root", str(root), "--write"])
    capsys.readouterr()
    after = yaml.safe_load(path.read_text())["services"]["ada"]["environment"]
    assert after == [e for e in yaml.safe_load(before)["services"]["ada"]["environment"]
                     if not e.startswith("COMMS_ADMIN_BEARER_TOKEN")]
    assert "KEEP=1" in after

    code, report = _check(root, "--operators", "nobody", capsys=capsys)
    assert not any(f["entry"] == "COMMS_ADMIN_BEARER_TOKEN" for f in report["findings"])


def test_drop_admin_removes_a_dictionary_style_entry_and_leaves_the_rest(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _fragment(root, "ada", _own(root, "ada"))
    path.write_text(yaml.safe_dump({"services": {"ada": {
        "environment": {"MIND_NAME": "ada", "MIND_ID": "id-ada", "MIND_KEY_FILE": "/run/mind-key/key",
                        "COMMS_ADMIN_BEARER_TOKEN": "${COMMS_ADMIN_BEARER_TOKEN}", "KEEP": "1"},
        "volumes": _own(root, "ada")}}}, sort_keys=False))

    code = mind_mounts.main(["drop-admin", "--root", str(root), "--write"])
    capsys.readouterr()

    after = yaml.safe_load(path.read_text())["services"]["ada"]["environment"]
    assert code == 0 and "COMMS_ADMIN_BEARER_TOKEN" not in after and after["KEEP"] == "1"


def test_drop_admin_removes_the_line_from_a_plain_env_file_and_keeps_the_other_lines(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    env = tmp_path / "skippy.env"
    env.write_text("A=1\nCOMMS_ADMIN_BEARER_TOKEN=not-printed\nB=2\n")

    dry = mind_mounts.main(["drop-admin", "--root", str(root), "--env-file", str(env)])
    out = capsys.readouterr().out
    assert dry == 0 and "COMMS_ADMIN_BEARER_TOKEN" in out and "not-printed" not in out
    assert "not-printed" in env.read_text()                  # a dry run writes nothing

    mind_mounts.main(["drop-admin", "--root", str(root), "--env-file", str(env), "--write"])
    capsys.readouterr()
    assert env.read_text() == "A=1\nB=2\n"


def test_drop_admin_refuses_to_write_a_result_that_no_longer_parses_and_leaves_the_file_as_it_was(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _fragment(root, "ada", _own(root, "ada"))
    # An administrator entry that owns a nested block: its line goes, its body stays,
    # and what is left is not a file that can be read.
    path.write_text(path.read_text().split("    environment:")[0]
                    + "    environment:\n      MIND_NAME: ada\n      COMMS_ADMIN_BEARER_TOKEN:\n"
                      "        nested: 1\n")
    before = path.read_text()

    code = mind_mounts.main(["drop-admin", "--root", str(root), "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and "would leave it unreadable" in out["error"]
    assert path.read_text() == before


def test_drop_admin_reports_an_env_file_it_cannot_read_and_fails(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))

    code = mind_mounts.main(["drop-admin", "--root", str(root), "--env-file", str(tmp_path / "gone.env")])
    out = json.loads(capsys.readouterr().out)

    assert code == 1 and "cannot read it" in out["changes"][0]["problem"]


# --- the tools' source is out of every mind's reach (story 891) ---------------------

def _with_tools(root: Path) -> Path:
    tools = root / "modules" / "hive-tools"
    tools.mkdir(parents=True)
    (tools / "hitl.py").write_text("# approval\n")
    return tools


def test_a_mind_that_mounts_the_dev_folder_holding_the_tools_source_is_named_even_with_the_operator_role(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _with_tools(root)
    _fragment(root, "ada", [f"{root.parent}:/mnt/dev:rw", *_own(root, "ada")])

    code, report = _check(root, "--operators", "id-ada", capsys=capsys)

    assert code == 1 and report["operators"] == ["ada"]
    assert any("Hive Tools source" in r for f in report["findings"] for r in f["reasons"])


def test_a_tmpfs_over_the_tools_source_makes_the_same_mount_pass(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _with_tools(root)
    path = _fragment(root, "ada", [f"{root.parent}:/mnt/dev:rw", *_own(root, "ada")])
    doc = yaml.safe_load(path.read_text())
    doc["services"]["ada"]["tmpfs"].append(f"/mnt/dev/{root.name}/modules/hive-tools:size=1k,mode=0")
    path.write_text(yaml.safe_dump(doc))

    code, report = _check(root, "--operators", "id-ada", capsys=capsys)

    assert not any("Hive Tools source" in r for f in report["findings"] for r in f["reasons"])


def test_hide_tools_adds_the_hiding_entry_to_a_container_file_and_changes_nothing_else(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _with_tools(root)
    path = _fragment(root, "ada", [f"{root.parent}:/mnt/dev:rw", *_own(root, "ada")], image_hidden=False)
    before = path.read_text()

    code = mind_mounts.main(["hide-tools", "--root", str(root)])
    dry = json.loads(capsys.readouterr().out)
    assert code == 0 and path.read_text() == before          # a dry run writes nothing
    assert sorted(dry["changes"][0]["add"]) == [f"/mnt/dev/{root.name}/modules/hive-tools:size=1k,mode=0",
                                                "/usr/src/app/modules/hive-tools:size=1k,mode=0"]

    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()
    after = yaml.safe_load(path.read_text())
    assert sorted(after["services"]["ada"]["tmpfs"]) == [f"/mnt/dev/{root.name}/modules/hive-tools:size=1k,mode=0",
                                                         "/usr/src/app/modules/hive-tools:size=1k,mode=0"]
    assert after["services"]["ada"]["volumes"] == yaml.safe_load(before)["services"]["ada"]["volumes"]

    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])      # nothing more to add
    assert json.loads(capsys.readouterr().out)["changes"] == []


def test_a_mount_of_the_tools_source_itself_cannot_be_hidden_and_is_reported(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    tools = _with_tools(root)
    _fragment(root, "ada", [f"{tools}:/tools:rw", *_own(root, "ada")])

    code = mind_mounts.main(["hide-tools", "--root", str(root)])
    out = json.loads(capsys.readouterr().out)

    assert code == 1 and "remove this mount" in out["changes"][0]["problem"]


# --- the folders above a protected path are mounts of their own; the override file; the order ---

def _full(root: Path, *left_out: str) -> list[str]:
    keep = [o for o in OVER if o not in left_out]
    return _writes(root, "ada", *_overlaid(root, *keep, "hive-edge-minds"), *_own_mounts(root, *OVER))


def _ancestor_findings(report) -> list[str]:
    return [r for f in report["findings"] for r in f["reasons"] if "could rename that folder" in r]


def test_a_mind_whose_protected_paths_sit_in_folders_that_are_not_mounts_of_their_own_is_named(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    # every protected path is laid over read-only, but no folder above one is a mount
    _fragment(root, "ada", _writes(root, "ada", *_overlaid(root, *OVER, "hive-edge-minds")))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    assert code == 1
    assert any("tools" in r and "its own mount" in r for r in _ancestor_findings(report)), \
        report["findings"]


def test_a_mind_whose_folders_above_each_protected_path_are_mounts_passes_that_part(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _full(root))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    assert _ancestor_findings(report) == []


def test_protect_gives_each_folder_above_a_protected_path_its_own_mount(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()

    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert f"{root}/tools/stateless:/usr/src/app/tools/stateless:rw" in volumes
    assert f"{root}/tools:/usr/src/app/tools:rw" in volumes
    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)
    assert _ancestor_findings(report) == []


def test_without_an_override_file_beside_the_stack_file_a_writing_mind_is_named_and_protect_makes_it(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _full(root, "docker-compose.override.yml"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)
    assert any("docker-compose.override.yml" == f["entry"] for f in report["findings"])

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()

    assert (root / "docker-compose.override.yml").read_text().strip() == "services: {}"
    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert any(v.endswith("docker-compose.override.yml:/usr/src/app/docker-compose.override.yml:ro")
               for v in volumes)
    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)
    assert not any(f["entry"] == "docker-compose.override.yml" for f in report["findings"])


def test_protect_before_hide_tools_refuses_loudly_and_changes_nothing(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada"))
    before = path.read_text()

    code = mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and "hide-tools" in out["error"]
    assert path.read_text() == before
    assert not (root / "docker-compose.override.yml").exists()


# --- parts of protect that nothing held (Nagatha, wave 24 e) ---

def test_protect_names_and_does_not_change_a_writable_mount_inside_a_protected_path_and_exits_1(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada", f"{root}/scripts:/work/scripts:rw"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    code = mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    report = json.loads(capsys.readouterr().out)

    assert code == 1 and report["ok"] is False
    problems = [p["problem"] for c in report["changes"] for p in c["problems"]]
    assert any("scripts" in p and "must be read-only" in p for p in problems)
    assert f"{root}/scripts:/work/scripts:rw" in yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]


def test_protect_lays_the_edge_repository_in_the_dev_folder_over_read_only(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()

    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert f"{root.parent}/hive-edge-minds:/mnt/dev/hive-edge-minds:ro" in volumes


def test_protect_adds_each_mount_once_when_two_protected_paths_share_a_folder_above_them(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    (root / "tools/stateless/release_record").mkdir(parents=True)   # beside mind_mounts
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()

    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert len(volumes) == len(set(volumes))
    assert volumes.count(f"{root}/tools/stateless:/usr/src/app/tools/stateless:rw") == 1


def test_protect_exits_0_when_every_mind_is_fully_covered_and_1_when_one_cannot_be_fixed(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()
    assert mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"]) == 0
    capsys.readouterr()

    _fragment(root, "ada", _writes(root, "ada", f"{root}/scripts:/work/scripts:rw"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()
    assert mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy"]) == 1


def test_protect_refuses_to_write_a_result_that_no_longer_parses_and_leaves_the_file(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()
    # the list the entries go after ends with a quoted entry and no line end: what is added
    # after it would run on from its closing quote, which is not a file that can be read
    doc = yaml.safe_load(path.read_text())["services"]["ada"]
    lines = [f"  ada:", "    tmpfs:"] + [f"      - {t}" for t in doc["tmpfs"]] + ["    volumes:"]
    lines += [f"      - '{v}'" for v in doc["volumes"]]
    path.write_text("services:\n" + "\n".join(lines))
    before = path.read_text()
    assert yaml.safe_load(before)

    code = mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and "would leave it unreadable" in out["error"]
    assert path.read_text() == before


# --- Nagatha, wave 24 f ---

def test_after_hide_tools_protect_adds_no_mount_inside_the_hidden_tools_source_and_the_check_stays_clean_of_it(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    (root / "modules" / "hive-tools" / "docker-compose.yml").write_text("services: {}\n")
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    code = mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()

    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert not [v for v in volumes if "hive-tools" in v], volumes
    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)
    assert not any("Hive Tools source" in r for f in report["findings"] for r in f["reasons"]), \
        report["findings"]


def test_protect_says_when_it_made_the_override_file_and_not_when_it_was_already_there_or_a_dry_run(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy"])
    assert json.loads(capsys.readouterr().out)["override_file_made"] is False

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    assert json.loads(capsys.readouterr().out)["override_file_made"] is True

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    assert json.loads(capsys.readouterr().out)["override_file_made"] is False


def test_protect_lays_each_protected_path_over_read_only_through_the_dev_folder_mount_too(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()

    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    assert f"{root}/scripts:/usr/src/app/scripts:ro" in volumes
    assert f"{root}/scripts:/mnt/dev/{root.name}/scripts:ro" in volumes


def test_a_git_pointer_file_is_refused_loudly_rather_than_laid_as_a_single_file_mount(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    _fragment(root, "ada", _full(root))
    git = root / ".git"
    if git.is_dir():
        import shutil
        shutil.rmtree(git)
    git.write_text("gitdir: /elsewhere/.git/worktrees/x\n")

    with pytest.raises(mind_mounts.Stop, match="pointer file"):
        mind_mounts.protected_paths(root)

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)
    assert code == 2 and "pointer file" in report["error"]


# --- the five names in the checkout's top folder ---------------------------------------

FIVE = ("compose.yaml", "compose.yml", "compose.override.yml", "compose.override.yaml",
        "docker-compose.override.yml")


def _with_the_five(root: Path) -> None:
    _operator_things(root)
    for name in FIVE:
        (root / name).write_text("")


def test_protect_lays_each_of_the_five_top_folder_names_over_read_only_at_every_checkout_path_and_adds_nothing_the_second_time(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _with_the_five(root)
    path = _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()
    volumes = yaml.safe_load(path.read_text())["services"]["ada"]["volumes"]
    for name in FIVE:
        assert f"{root}/{name}:/usr/src/app/{name}:ro" in volumes, name
        assert f"{root}/{name}:/mnt/dev/{root.name}/{name}:ro" in volumes, name

    written = path.read_text()
    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    assert json.loads(capsys.readouterr().out)["changes"] == []
    assert path.read_text() == written


def test_the_check_names_a_mind_whose_writable_checkout_has_no_read_only_mount_on_one_of_the_five(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _with_the_five(root)
    _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    capsys.readouterr()
    path = root / "minds" / "ada" / "container" / "compose.yaml"
    path.write_text("".join(l for l in path.read_text().splitlines(keepends=True)
                            if "/compose.yml:" not in l))

    code, report = _check(root, "--operators", "id-skippy", capsys=capsys)

    assert code == 1
    assert any(f["mind"] == "ada" and any(f"{root}/compose.yml," in r for r in f["reasons"])
               for f in report["findings"])


def _mountinfo(*points: str, options: str = "ro,relatime", root: str = "/") -> str:
    return "".join(f"1 2 0:1 {root} {p} {options} - ext4 /dev/x rw\n" for p in points)


def test_the_live_check_names_the_mind_and_the_name_of_a_dropped_mount_and_a_file_that_lost_its_flag(
        tmp_path):
    root = _install(tmp_path, minds=("ada",))
    _with_the_five(root)
    path = _fragment(root, "ada", [f"{root}:/usr/src/app:rw", *_own(root, "ada")])
    held = ["/usr/src/app/" + n for n in FIVE]

    def mountinfo(container):
        assert container == "hive-mind-ada"
        # compose.yml was deleted on the host: its source shows as deleted; compose.override.yml is gone
        pts = [h for h in held if not h.endswith("compose.override.yml")]
        return _mountinfo(*[p for p in pts if not p.endswith("/compose.yml")]) + \
            _mountinfo("/usr/src/app/compose.yml", root="/compose.yml//deleted")

    def flags(p):
        return "--------------e-------" if p.name == "compose.override.yaml" else "----i---------e-------"

    live = mind_mounts.Live(mountinfo=mountinfo, flags=flags)
    report = mind_mounts.check(root, [path], None, None, [], {"nobody"}, live=live)

    ada = {f["entry"] for f in report["findings"] if f["mind"] == "ada"}
    assert {"compose.yml", "compose.override.yml"} <= ada
    assert "compose.yaml" not in ada
    host = {f["entry"] for f in report["findings"] if f["mind"] == "host"}
    assert host == {"compose.override.yaml"}


def test_the_live_check_names_a_missing_file_on_the_host_and_a_mind_it_could_not_find_and_fails(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    (root / "compose.yml").unlink()
    (root / "docker-compose.override.yml").write_text("services: {}\n")
    path = _fragment(root, "ada", [f"{root}:/usr/src/app:rw", *_own(root, "ada")])
    live = mind_mounts.Live(mountinfo=lambda c: None, flags=lambda p: "----i----")

    report = mind_mounts.check(root, [path], None, None, [], {"nobody"}, live=live)

    host = {f["entry"] for f in report["findings"] if f["mind"] == "host"}
    assert host == {"compose.yml"}
    lost = [f for f in report["findings"] if f["mind"] == "ada" and f["entry"] == "hive-mind-ada"]
    assert lost and "no running container" in lost[0]["reasons"][0]
    assert report["ok"] is False and report["not_running"] == ["ada"]


def test_protect_names_a_missing_one_of_the_five_and_exits_1_rather_than_ending_clean(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    _operator_things(root)
    (root / "compose.override.yaml").unlink()
    _fragment(root, "ada", _writes(root, "ada"))
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    code = mind_mounts.main(["protect", "--root", str(root), "--operators", "id-skippy", "--write"])
    report = json.loads(capsys.readouterr().out)

    assert code == 1
    problems = [p["entry"] for c in report["changes"] if c["mind"] == "host" for p in c["problems"]]
    assert problems == ["compose.override.yaml"]


# --- the copy of the tools' source built into a mind's image (story 891) ---
IMAGE_COPY = "/usr/src/app/modules/hive-tools"
FROM_GITHUB = "https://github.com/danielstewart77/hive-mind.git#master"


def _built_from(path: Path, context: str | None, tmpfs=(), volumes=()) -> None:
    doc = yaml.safe_load(path.read_text())
    (service,) = doc["services"].values()
    if context is None:
        service["image"] = "ghcr.io/x/hive-mind:latest"
    else:
        service["build"] = {"context": context}
    if tmpfs:
        service["tmpfs"] = list(tmpfs)
    service["volumes"] = [*service["volumes"], *volumes]
    path.write_text(yaml.safe_dump(doc, sort_keys=False))


def test_the_check_names_every_mind_whose_image_may_hold_the_tools_source_and_none_that_hide_it_in_any_written_form(
        tmp_path, capsys):
    names = ("gh", "ready", "folder", "short", "longtmpfs", "volumetmpfs")
    root = _install(tmp_path, minds=names)
    frags = {n: _fragment(root, n, _own(root, n), image_hidden=False) for n in names}
    _built_from(frags["gh"], FROM_GITHUB)
    _built_from(frags["ready"], None)
    _built_from(frags["folder"], str(root))
    _built_from(frags["short"], FROM_GITHUB, tmpfs=[f"{IMAGE_COPY}:size=1k,mode=0"])
    _built_from(frags["longtmpfs"], FROM_GITHUB, volumes=[{"type": "tmpfs", "target": IMAGE_COPY}])
    _built_from(frags["volumetmpfs"], str(root), volumes=[{"type": "tmpfs", "target": IMAGE_COPY}])

    code, report = _check(root, "--operators", "id-gh", capsys=capsys)   # the role changes nothing here

    assert code == 1
    image = {f["mind"]: f["reasons"][0] for f in report["findings"] if f["kind"] == "image"}
    assert set(image) == {"gh", "ready", "folder"}
    assert "is built from https://github.com" in image["gh"]
    for mind in ("ready", "folder"):
        assert "cannot tell" in image[mind] and IMAGE_COPY in image[mind]
    assert "no build" in image["ready"]
    # Each says only what the check knows of its kind: a folder build's ignore file
    # leaves the tools out; a ready-made image is unknown; neither claims an old image holds it.
    assert "leaves `modules/` out" in image["folder"]
    assert "leaves `modules/` out" not in image["ready"] and "cannot see" in image["ready"]
    assert not any("still does" in text for text in image.values())


def test_hide_tools_gives_every_mind_not_already_hidden_the_empty_mount_however_it_is_built_and_says_which(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea", "cy", "dee"))
    _built_from(_fragment(root, "ada", _own(root, "ada"), image_hidden=False), FROM_GITHUB)
    _built_from(_fragment(root, "bea", _own(root, "bea"), image_hidden=False), None)
    _built_from(_fragment(root, "cy", _own(root, "cy"), image_hidden=False), str(root))
    dee = _fragment(root, "dee", _own(root, "dee"), image_hidden=False)
    _built_from(dee, FROM_GITHUB, volumes=[{"type": "tmpfs", "target": IMAGE_COPY}])
    before = dee.read_text()

    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    out = json.loads(capsys.readouterr().out)

    mask = f"{IMAGE_COPY}:size=1k,mode=0"
    assert {c["mind"]: c["add"] for c in out["changes"]} == {
        "ada": [mask], "bea": [mask], "cy": [mask]}
    for name in ("ada", "bea", "cy"):
        doc = yaml.safe_load((root / "minds" / name / "container" / "compose.yaml").read_text())
        assert mask in doc["services"][name]["tmpfs"]
    assert dee.read_text() == before
    code, report = _check(root, "--operators", "nobody", capsys=capsys)
    assert code == 0, report


def test_the_check_gives_each_image_finding_the_line_of_that_minds_own_build_not_the_files_first(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    path = root / "minds" / "ada" / "container" / "compose.yaml"
    doc = {"services": {}}
    for name in ("ada", "bea"):
        doc["services"][name] = {
            "build": {"context": str(root)},
            "environment": [f"MIND_NAME={name}", f"MIND_ID=id-{name}", "MIND_KEY_FILE=/run/mind-key/key"],
            "volumes": _own(root, name)}
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    lines = path.read_text().splitlines()

    code, report = _check(root, "--compose", str(path), "--operators", "nobody", capsys=capsys)

    found = {f["mind"]: f["line"] for f in report["findings"] if f["kind"] == "image"}
    assert set(found) == {"ada", "bea"}
    assert found["ada"] < found["bea"]
    for name, number in found.items():
        assert lines[number - 1].strip() == "build:"
        assert any(l.strip() == f"{name}:" for l in lines[:number - 1])
        assert [l.strip() for l in lines[:number - 1] if l.strip() in ("ada:", "bea:")][-1] == f"{name}:"


def test_hide_tools_gives_a_mind_with_neither_a_volumes_nor_a_tmpfs_list_the_empty_mount_and_the_file_still_reads(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    bare = root / "minds" / "ada" / "container" / "compose.yaml"
    bare.write_text("services:\n  ada:\n    image: ghcr.io/x/hive-mind:latest\n"
                    "    environment:\n      - MIND_NAME=ada\n      - MIND_ID=id-ada\n")
    other = _fragment(root, "bea", _own(root, "bea"), image_hidden=False)

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    out = json.loads(capsys.readouterr().out)

    mask = f"{IMAGE_COPY}:size=1k,mode=0"
    assert code == 0 and "error" not in out
    assert {c["mind"]: c["add"] for c in out["changes"]} == {"ada": [mask], "bea": [mask]}
    doc = yaml.safe_load(bare.read_text())
    assert doc["services"]["ada"]["tmpfs"] == [mask]
    assert doc["services"]["ada"]["environment"] == ["MIND_NAME=ada", "MIND_ID=id-ada"]
    assert mask in yaml.safe_load(other.read_text())["services"]["bea"]["tmpfs"]
    mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    assert json.loads(capsys.readouterr().out)["changes"] == []


def test_hide_tools_puts_the_empty_mount_in_the_minds_own_service_not_in_another_that_lists_it_under_depends_on(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    path = root / "minds" / "ada" / "container" / "compose.yaml"
    env = lambda n: [f"MIND_NAME={n}", f"MIND_ID=id-{n}"]
    path.write_text(yaml.safe_dump({"services": {
        "ada": {"environment": env("ada"), "volumes": _own(root, "ada"),
                "tmpfs": [f"{IMAGE_COPY}:size=1k,mode=0"],
                "depends_on": {"bea": {"condition": "service_started"}}},
        "bea": {"environment": env("bea"), "volumes": _own(root, "bea")}}}, sort_keys=False))

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--compose", str(path), "--write"])
    capsys.readouterr()

    doc = yaml.safe_load(path.read_text())
    assert code == 0
    assert doc["services"]["bea"]["tmpfs"] == [f"{IMAGE_COPY}:size=1k,mode=0"]
    assert doc["services"]["ada"]["depends_on"] == {"bea": {"condition": "service_started"}}
    _, report = _check(root, "--compose", str(path), "--operators", "nobody", capsys=capsys)
    assert not [f for f in report["findings"] if f["kind"] == "image"]


def _bare_ada(root: Path, extra: str = "", before: str = "") -> Path:
    path = root / "minds" / "ada" / "container" / "compose.yaml"
    path.write_text(before + "services:\n  ada:\n    image: ghcr.io/x/hive-mind:latest\n"
                    "    environment:\n      - MIND_NAME=ada\n      - MIND_ID=id-ada\n" + extra)
    return path


def test_hide_tools_gives_a_mind_with_a_long_form_tmpfs_volume_a_service_level_tmpfs_list_and_a_file_that_reads(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _bare_ada(root, "    volumes:\n      - type: tmpfs\n        target: /run\n"
                           "        tmpfs:\n          size: 100\n")

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    ada = yaml.safe_load(path.read_text())["services"]["ada"]
    assert code == 0
    assert ada["tmpfs"] == [f"{IMAGE_COPY}:size=1k,mode=0"]
    assert ada["volumes"] == [{"type": "tmpfs", "target": "/run", "tmpfs": {"size": 100}}]


def test_hide_tools_puts_the_empty_mount_in_the_minds_service_not_in_a_top_level_volume_named_like_it(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _bare_ada(root, before="volumes:\n  ada:\nnetworks:\n  ada:\n    driver: bridge\n")

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    doc = yaml.safe_load(path.read_text())
    assert code == 0
    assert doc["services"]["ada"]["tmpfs"] == [f"{IMAGE_COPY}:size=1k,mode=0"]
    assert doc["volumes"] == {"ada": None} and doc["networks"] == {"ada": {"driver": "bridge"}}


def test_hide_tools_stops_and_leaves_the_file_unchanged_for_a_tmpfs_written_as_an_empty_list_or_a_string(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    for written in ("[]", "/run"):
        path = _bare_ada(root, f"    tmpfs: {written}\n")
        before = path.read_text()

        code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
        out = json.loads(capsys.readouterr().out)

        assert code == 2 and out["kind"] == "Stop"
        assert "ada has a tmpfs written in a form this step does not edit" in out["error"]
        assert path.read_text() == before


def test_hide_tools_writes_nothing_and_says_so_when_the_result_would_drop_a_tmpfs_the_mind_inherits(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = root / "minds" / "ada" / "container" / "compose.yaml"
    path.write_text("x-base: &base\n  tmpfs:\n    - /run\n"
                    "services:\n  ada:\n    <<: *base\n    image: ghcr.io/x/hive-mind:latest\n"
                    "    environment:\n      - MIND_NAME=ada\n      - MIND_ID=id-ada\n")
    before = path.read_text()

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and out["kind"] == "Stop"
    assert "nothing was written" in out["error"] and f"{IMAGE_COPY}:size=1k,mode=0" in out["error"]
    assert path.read_text() == before


def test_hide_tools_writes_a_mind_that_inherits_through_a_merge_key_and_keeps_what_it_inherits(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = root / "minds" / "ada" / "container" / "compose.yaml"
    path.write_text("x-base: &base\n  restart: always\n"
                    "services:\n  ada:\n    <<: *base\n    image: ghcr.io/x/hive-mind:latest\n"
                    "    environment:\n      - MIND_NAME=ada\n      - MIND_ID=id-ada\n")

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    ada = yaml.safe_load(path.read_text())["services"]["ada"]
    assert code == 0 and ada["restart"] == "always"
    assert ada["tmpfs"] == [f"{IMAGE_COPY}:size=1k,mode=0"]


def test_hide_tools_keeps_a_files_windows_line_endings_and_adds_to_a_file_with_no_final_newline(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _bare_ada(root, "    tmpfs:\n      - /run")
    path.write_bytes(path.read_text().replace("\n", "\r\n").encode())

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    data = path.read_bytes()
    assert code == 0 and b"\n" not in data.replace(b"\r\n", b"")
    assert yaml.safe_load(data)["services"]["ada"]["tmpfs"] == ["/run", f"{IMAGE_COPY}:size=1k,mode=0"]


def test_hide_tools_writes_no_file_at_all_when_a_later_file_cannot_be_edited(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    good = _bare_ada(root)
    bad = root / "minds" / "bea" / "container" / "compose.yaml"
    bad.write_text("services:\n  bea: {environment: [MIND_NAME=bea, MIND_ID=id-bea]}\n")
    before = good.read_text()

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--compose", str(good),
                             "--compose", str(bad), "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and out["kind"] == "Stop" and str(bad) in out["error"]
    assert "add its empty mount by hand" in out["error"]
    assert good.read_text() == before


def test_hide_tools_without_write_stops_on_a_file_it_could_not_edit_so_a_dry_run_does_not_promise_it(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("bea",))
    bad = root / "minds" / "bea" / "container" / "compose.yaml"
    bad.write_text("services:\n  bea: {environment: [MIND_NAME=bea, MIND_ID=id-bea]}\n")

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--compose", str(bad)])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and "cannot find the service bea to edit" in out["error"]


def test_hide_tools_refuses_a_file_that_would_hold_a_key_twice_and_writes_nothing(tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _bare_ada(root, "    tmpfs: # masks\n      - /run\n    tmpfs:\n      - /tmp\n")
    before = path.read_text()

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and out["kind"] == "Stop"
    assert path.read_text() == before


def test_hide_tools_stops_in_a_sentence_naming_the_file_for_a_service_it_cannot_find_by_its_own_line(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _bare_ada(root).parent / "compose.yaml"
    path.write_text("services:\n  ada: &m\n    image: x\n    environment:\n"
                    "      - MIND_NAME=ada\n      - MIND_ID=id-ada\n")
    before = path.read_text()

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and str(path) in out["error"] and "by hand" in out["error"]
    assert path.read_text() == before


def test_a_run_stopped_by_one_file_still_reports_the_mind_that_mounts_the_tools_source_in_another(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada", "bea"))
    tools = _with_tools(root)
    exposed = _fragment(root, "ada", [f"{tools}:/tools:rw", *_own(root, "ada")])
    broken = root / "minds" / "bea" / "container" / "compose.yaml"
    broken.write_bytes(b"services:\n  bea:\n    environment: [MIND_NAME=bea]\n\xff\xfe\n")
    before = exposed.read_text()

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--compose", str(exposed),
                             "--compose", str(broken), "--write"])
    out = json.loads(capsys.readouterr().out)

    assert code == 2 and out["kind"] == "Stop" and str(broken) in out["error"]
    problems = [c for c in out["changes"] if "problem" in c]
    assert [(c["mind"], c["file"]) for c in problems] == [("ada", str(exposed))]
    assert "can still see the tools' source until this mount is removed" in problems[0]["problem"]
    assert exposed.read_text() == before


def test_hide_tools_adds_the_empty_mount_after_a_volumes_list_that_ends_the_file_with_no_newline(
        tmp_path, capsys):
    root = _install(tmp_path, minds=("ada",))
    path = _bare_ada(root, "    volumes:\n      - /srv/a:/a:ro")

    code = mind_mounts.main(["hide-tools", "--root", str(root), "--write"])
    capsys.readouterr()

    ada = yaml.safe_load(path.read_text())["services"]["ada"]
    assert code == 0 and ada["volumes"] == ["/srv/a:/a:ro"]
    assert ada["tmpfs"] == [f"{IMAGE_COPY}:size=1k,mode=0"]
