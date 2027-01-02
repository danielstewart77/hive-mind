"""The project folders a containerised Mind can reach.

Every test here drives the real fragment reader and writer against a real
file on disk: what is stubbed is the far side of the socket (Hive Tools,
which holds the docker socket) and nothing else.
"""

import json
import os
import sys
from unittest.mock import AsyncMock

import pytest
import yaml
from fastapi import HTTPException
from starlette.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import auth
import configuration_data
import mind_mounts as mind_mounts_module
import main as main_mod
import accounts

FRAGMENT = """\
services:
  atlas:
    build:
      context: ../../..
    container_name: hive-mind-atlas
    environment:
      - MIND_NAME=atlas
    volumes:
      # The hive's own checkout, read-only.
      - ${HOST_PROJECT_DIR:-.}:/usr/src/app:ro
      # The one directory this Mind writes.
      - ${HOST_PROJECT_DIR:-.}/minds/atlas:/usr/src/app/minds/atlas:rw
      # The project folders the operator granted.
      - ${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw
    restart: unless-stopped
    networks:
      - hivemind
"""


@pytest.fixture()
def client(tmp_path, monkeypatch):
    minds_dir = tmp_path / "minds"
    (minds_dir / "atlas" / "container").mkdir(parents=True)
    (minds_dir / "atlas" / "runtime.yaml").write_text(
        "name: atlas\nharness: claude_cli\ndeployment: container\nremote: false\n"
    )
    (minds_dir / "atlas" / "container" / "compose.yaml").write_text(FRAGMENT)
    (minds_dir / "edgy" / "container").mkdir(parents=True)
    (minds_dir / "edgy" / "container" / "compose.yaml").write_text(
        FRAGMENT.replace("atlas", "edgy")
    )
    (minds_dir / "edgy" / "runtime.yaml").write_text(
        "name: edgy\nharness: claude_cli\ndeployment: systemd\nremote: false\n"
    )

    dev = tmp_path / "Dev"
    (dev / "model-testing").mkdir(parents=True)
    (dev / "hive_mind" / "minds").mkdir(parents=True)
    (dev / "secrets-elsewhere").mkdir()
    (tmp_path / "outside" / "anything").mkdir(parents=True)
    (dev / "escape").symlink_to(tmp_path / "outside")

    monkeypatch.setenv("HIVE_SECRET_KEY", "test-secret")
    monkeypatch.setenv("HIVE_MIND_PROJECT_PATH", "/host/hive_mind")
    env_file = tmp_path / "hive_mind.env"
    env_file.write_text("HOST_DEV_DIR=/host/Dev\nLUCENT_BEARER_TOKEN=x\n")
    monkeypatch.setenv(
        "MIND_COMPOSE_TARGETS",
        json.dumps(
            {
                "atlas": {
                    "fragment": str(minds_dir / "atlas" / "container" / "compose.yaml"),
                    "project_path": "/host/hive_mind",
                    "service": "atlas",
                    "env_file": str(env_file),
                }
            }
        ),
    )
    monkeypatch.setenv(
        "MIND_MOUNT_ROOTS",
        json.dumps(
            [
                {
                    "key": "dev",
                    "label": "Dev",
                    "compose_var": "HOST_DEV_DIR",
                    "console_path": str(dev),
                    "container_root": "/mnt/dev",
                }
            ]
        ),
    )
    monkeypatch.setattr(configuration_data, "HIVE_MIND_MINDS_DIR", minds_dir)
    # The older tests here describe a mind that may write its folders: one that
    # holds the operator role. The tests at the end of this file turn it off.
    roles = {"operator": True}
    monkeypatch.setattr(
        main_mod.store, "roles_of",
        AsyncMock(side_effect=lambda mind_id: [{"slug": "operator", "id": 1, "name": "Operator"}]
                  if roles["operator"] else []))
    monkeypatch.setattr(main_mod, "_mind_id_for", AsyncMock(return_value="mind-atlas"))
    monkeypatch.setattr(configuration_data, "HIVE_MIND_MINDS_CONFIG_DIR", minds_dir)
    monkeypatch.setattr(
        main_mod,
        "_hive_tools_request",
        AsyncMock(return_value={"status": "success", "return_code": 0}),
    )
    user = accounts.make_user("daniel", "secret-pass", is_admin=True, replace=True)
    test_client = TestClient(main_mod.app)
    test_client.cookies.set(auth.SESSION_COOKIE_NAME, accounts.session_token(user))
    test_client.roles = roles
    test_client.fragment = minds_dir / "atlas" / "container" / "compose.yaml"
    test_client.dev = dev
    return test_client


def _revision(client, name="atlas"):
    return client.get("/api/minds/" + name + "/mounts").json()["revision"]


def _save(client, mounts, name="atlas", revision=None):
    return client.put(
        "/api/minds/" + name + "/mounts",
        json={
            "mounts": mounts,
            "revision": revision if revision is not None else _revision(client, name),
        },
    )


def _volumes(client):
    document = yaml.safe_load(client.fragment.read_text())
    return document["services"]["atlas"]["volumes"]


def test_reading_reports_the_project_folders_apart_from_the_infrastructure_mounts(client):
    body = client.get("/api/minds/atlas/mounts").json()

    assert body["editable"] is True
    assert [(row["path"], row["container_path"], row["writable"]) for row in body["mounts"]] == [
        ("model-testing", "/mnt/dev/model-testing", True)
    ]
    assert [row["container_path"] for row in body["infrastructure"]] == [
        "/usr/src/app",
        "/usr/src/app/minds/atlas",
    ]


def test_saving_writes_the_chosen_folders_and_leaves_every_other_line_intact(client):
    before = client.fragment.read_text().splitlines()

    response = _save(client, [
                {"root": "dev", "path": "model-testing", "writable": True},
                {"root": "dev", "path": "hive_mind/minds", "writable": True},
            ])

    assert response.status_code == 200, response.json()
    assert _volumes(client) == [
        "${HOST_PROJECT_DIR:-.}:/usr/src/app:ro",
        "${HOST_PROJECT_DIR:-.}/minds/atlas:/usr/src/app/minds/atlas:rw",
        "${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw",
        "${HOST_DEV_DIR}/hive_mind/minds:/mnt/dev/minds:rw",
    ]
    after = client.fragment.read_text().splitlines()
    # Every line that was not a project mount survives, comments included. The
    # only addition is the entry that hides the tools' source (story 891).
    assert [line for line in before if "HOST_DEV_DIR" not in line] == [
        line for line in after
        if "HOST_DEV_DIR" not in line and "modules/hive-tools" not in line
        and line.strip() != "tmpfs:"
    ]
    assert "      # The project folders the operator granted." in after


def test_a_removed_folder_leaves_the_fragment_without_it(client):
    response = _save(client, [])

    assert response.status_code == 200, response.json()
    assert _volumes(client) == [
        "${HOST_PROJECT_DIR:-.}:/usr/src/app:ro",
        "${HOST_PROJECT_DIR:-.}/minds/atlas:/usr/src/app/minds/atlas:rw",
    ]
    assert response.json()["mounts"] == []


@pytest.mark.parametrize(
    "path,reason",
    [
        # A dot-dot is refused as a name before it is resolved at all.
        ("../outside", "not a name this control can write"),
        ("model-testing/../../outside", "not a name this control can write"),
        # A symlink pointing out of the root, and a real folder reached
        # through it: both exist on disk and carry ordinary names, so the only
        # thing that can refuse them is where they resolve to.
        ("escape", "outside Dev"),
        ("escape/anything", "outside Dev"),
        # An absolute path whose tail does exist under the root: refused as
        # absolute rather than quietly answered with that folder.
        ("/model-testing", "relative to its root"),
    ],
)
def test_a_folder_outside_the_declared_roots_is_refused(client, path, reason):
    response = _save(client, [{"root": "dev", "path": path, "writable": True}])

    assert response.status_code == 400, response.json()
    assert reason in response.json()["detail"]
    # Refused before anything was written: the fragment still holds what it did.
    assert _volumes(client)[-1] == "${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw"


def test_browsing_names_a_folder_pointing_out_of_the_root_rather_than_dropping_it(client):
    listing = client.get("/api/minds/atlas/mounts/folders?root=dev").json()

    offered = {folder["name"]: folder for folder in listing["folders"]}
    # Present, and said to be unmountable: a browser that hid it could not be
    # trusted about absence either.
    assert offered["escape"]["mountable"] is False
    assert offered["model-testing"]["mountable"] is True
    assert offered["model-testing"]["path"] == "model-testing"


def test_a_volumes_block_this_writer_cannot_rewrite_refuses_rather_than_mangling_it(client):
    # A flow-style list is valid compose and is not what the line rewriter
    # understands, so the save refuses whole and the file is left alone.
    client.fragment.write_text(
        FRAGMENT.replace(
            """    volumes:
      # The hive's own checkout, read-only.
      - ${HOST_PROJECT_DIR:-.}:/usr/src/app:ro
      # The one directory this Mind writes.
      - ${HOST_PROJECT_DIR:-.}/minds/atlas:/usr/src/app/minds/atlas:rw
      # The project folders the operator granted.
      - ${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw
""",
            '    volumes: ["${HOST_PROJECT_DIR:-.}:/usr/src/app:ro"]\n',
        )
    )
    original = client.fragment.read_text()

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 400, response.json()
    assert client.fragment.read_text() == original


def test_the_fragments_own_permissions_survive_the_save(client):
    os.chmod(client.fragment, 0o640)

    _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert client.fragment.stat().st_mode & 0o777 == 0o640


def test_creating_a_folder_lands_under_a_declared_root_and_nowhere_else(client):
    made = client.post(
        "/api/minds/atlas/mounts/folders",
        json={"root": "dev", "parent": "model-testing", "name": "fresh-run"},
    )

    assert made.status_code == 200, made.json()
    assert made.json()["path"] == "model-testing/fresh-run"
    assert (client.dev / "model-testing" / "fresh-run").is_dir()

    escaped = client.post(
        "/api/minds/atlas/mounts/folders",
        json={"root": "dev", "parent": "escape", "name": "planted"},
    )
    assert escaped.status_code == 400, escaped.json()
    assert not (client.dev.parent / "outside" / "planted").exists()

    traversed = client.post(
        "/api/minds/atlas/mounts/folders",
        json={"root": "dev", "parent": "", "name": "../planted"},
    )
    assert traversed.status_code == 400, traversed.json()
    assert not (client.dev.parent / "planted").exists()


def test_a_save_that_does_not_parse_back_as_what_was_chosen_refuses_whole(client):
    # A fragment whose service carries the key twice: a YAML reader takes the
    # last block, so a rewrite of the first one parses cleanly while declaring
    # none of the folders that were asked for.
    client.fragment.write_text(
        FRAGMENT.replace(
            "    restart: unless-stopped\n",
            "    volumes:\n      - ${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw\n"
            "    restart: unless-stopped\n",
        )
    )
    original = client.fragment.read_text()

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 400, response.json()
    assert client.fragment.read_text() == original


def test_two_folders_that_would_mount_at_one_path_are_refused(client):
    response = _save(client, [
                {"root": "dev", "path": "hive_mind/minds", "writable": True},
                {"root": "dev", "path": "model-testing", "writable": True},
                {"root": "dev", "path": "hive_mind/minds", "writable": False},
            ])

    assert response.status_code == 400, response.json()
    assert "/mnt/dev/minds" in response.json()["detail"]


def test_a_successful_write_asks_hive_tools_to_bring_up_that_one_service(client):
    response = _save(client, [{"root": "dev", "path": "model-testing", "writable": True}])

    assert response.status_code == 200, response.json()
    assert response.json()["recreated"] is True
    method, path = main_mod._hive_tools_request.await_args.args[:2]
    params = main_mod._hive_tools_request.await_args.kwargs["params"]
    assert (method, path) == ("POST", "/docker/up")
    assert params == {"path": "/host/hive_mind", "service": "atlas"}


def test_a_recreate_that_fails_is_reported_as_a_failure_not_as_a_save_that_worked(client):
    main_mod._hive_tools_request.return_value = {
        "status": "error",
        "return_code": 1,
        "stderr": "no such service",
    }

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 502, response.json()
    assert "no such service" in response.json()["detail"]
    # The fragment still took the edit — the recreate is what did not happen.
    assert "${HOST_DEV_DIR}/hive_mind:/mnt/dev/hive_mind:rw" in _volumes(client)


def test_a_recreate_waiting_on_approval_is_not_reported_as_applied(client):
    main_mod._hive_tools_request.return_value = {
        "hitl_request_id": "abc-123",
        "status": "pending",
    }

    body = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}]).json()

    assert body["saved"] is True
    assert body["recreated"] is False
    assert body["operation_id"] == "abc-123"


def test_a_read_only_row_is_written_read_only_and_a_writable_row_writable(client):
    _save(client, [
                {"root": "dev", "path": "model-testing", "writable": False},
                {"root": "dev", "path": "hive_mind", "writable": True},
            ])

    assert _volumes(client)[-2:] == [
        "${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:ro",
        "${HOST_DEV_DIR}/hive_mind:/mnt/dev/hive_mind:rw",
    ]
    rows = client.get("/api/minds/atlas/mounts").json()["mounts"]
    assert [(row["name"], row["writable"]) for row in rows] == [
        ("model-testing", False),
        ("hive_mind", True),
    ]


def test_a_mind_that_is_not_a_container_reports_its_mounts_as_not_editable(client):
    body = client.get("/api/minds/edgy/mounts").json()

    assert body["editable"] is False
    assert body["deployment"] == "systemd"
    assert body["mounts"] == []

    refused = _save(
        client, [{"root": "dev", "path": "hive_mind", "writable": True}], name="edgy",
        revision="whatever",
    )
    assert refused.status_code == 400
    assert main_mod._hive_tools_request.await_count == 0


def test_a_save_carrying_a_stale_revision_is_refused_and_changes_nothing(client):
    stale = _revision(client)
    _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])
    written = client.fragment.read_text()

    response = _save(
        client,
        [{"root": "dev", "path": "model-testing", "writable": False}],
        revision=stale,
    )

    assert response.status_code == 409, response.json()
    assert client.fragment.read_text() == written


def test_a_mount_carrying_a_mode_option_is_listed_as_one_this_control_may_not_edit(client):
    # `ro,z` reads as writable under a naive check, and a save that rewrites
    # three fields from a boolean would drop the label and widen the mount.
    client.fragment.write_text(
        FRAGMENT.replace(
            "- ${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw",
            "- ${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:ro,z",
        )
    )

    body = client.get("/api/minds/atlas/mounts").json()

    assert body["mounts"] == []
    assert "${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:ro,z" in [
        row["spec"] for row in body["infrastructure"]
    ]
    # And it survives a save of something else, untouched.
    _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])
    assert "${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:ro,z" in _volumes(client)


def test_a_fragment_whose_last_line_has_no_newline_still_takes_a_new_folder(client):
    client.fragment.write_text(
        """services:
  atlas:
    container_name: hive-mind-atlas
    volumes:
      - ${HOST_PROJECT_DIR:-.}:/usr/src/app:ro"""
    )

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 200, response.json()
    assert _volumes(client) == [
        "${HOST_PROJECT_DIR:-.}:/usr/src/app:ro",
        "${HOST_DEV_DIR}/hive_mind:/mnt/dev/hive_mind:rw",
    ]


def test_a_row_that_does_not_say_whether_it_is_writable_is_refused(client):
    response = _save(client, [{"root": "dev", "path": "hive_mind"}])

    assert response.status_code == 400, response.json()
    assert "writable" in response.json()["detail"]


def test_creating_a_folder_that_is_already_there_is_refused_rather_than_reported_as_made(client):
    response = client.post(
        "/api/minds/atlas/mounts/folders",
        json={"root": "dev", "parent": "", "name": "model-testing"},
    )

    assert response.status_code == 400, response.json()
    assert "already exists" in response.json()["detail"]


def test_a_folder_whose_name_compose_would_reinterpret_is_not_offered(client):
    (client.dev / "dollar$name").mkdir()

    listing = client.get("/api/minds/atlas/mounts/folders?root=dev").json()
    offered = {folder["name"]: folder for folder in listing["folders"]}
    assert offered["dollar$name"]["mountable"] is False

    refused = _save(client, [{"root": "dev", "path": "dollar$name", "writable": True}])
    assert refused.status_code == 400, refused.json()


def test_a_project_folder_deleted_on_the_host_is_reported_as_missing(client):
    (client.dev / "model-testing").rmdir()

    rows = client.get("/api/minds/atlas/mounts").json()["mounts"]

    assert [(row["name"], row["missing"]) for row in rows] == [("model-testing", True)]


def test_a_root_whose_compose_variable_the_project_does_not_define_is_refused(
    client, tmp_path, monkeypatch
):
    # An undefined variable expands to nothing, so the bind source becomes an
    # absolute path at the filesystem root: a folder Docker creates empty and
    # root-owned while the page shows the one that was picked.
    monkeypatch.setenv(
        "MIND_MOUNT_ROOTS",
        json.dumps(
            [
                {
                    "key": "dev",
                    "label": "Dev",
                    "compose_var": "HOST_NOTES_DIR",
                    "console_path": str(client.dev),
                    "container_root": "/mnt/notes",
                }
            ]
        ),
    )

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 400, response.json()
    assert "HOST_NOTES_DIR" in response.json()["detail"]


def test_a_recreate_this_console_could_not_even_ask_for_still_says_the_file_was_written(client):
    main_mod._hive_tools_request.side_effect = HTTPException(
        status_code=503, detail="Hive Tools authorization is not configured"
    )

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 502, response.json()
    assert "were written" in response.json()["detail"]
    assert "${HOST_DEV_DIR}/hive_mind:/mnt/dev/hive_mind:rw" in _volumes(client)


def test_a_fragment_reached_through_a_symlink_is_written_through_it(client, tmp_path):
    real = tmp_path / "real-compose.yaml"
    real.write_text(client.fragment.read_text())
    client.fragment.unlink()
    client.fragment.symlink_to(real)

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 200, response.json()
    assert client.fragment.is_symlink()
    assert "${HOST_DEV_DIR}/hive_mind:/mnt/dev/hive_mind:rw" in real.read_text()


def test_a_malformed_mount_root_configuration_is_reported_rather_than_raised(
    client, monkeypatch
):
    monkeypatch.setenv("MIND_MOUNT_ROOTS", json.dumps([{"key": "dev", "label": "Dev"}]))

    response = client.get("/api/minds/atlas/mounts")

    assert response.status_code == 400, response.json()
    assert "compose_var" in response.json()["detail"]


def test_a_container_whose_compose_file_this_console_cannot_reach_shows_no_control(client):
    # Mordecai is a container, and his mounts live in his own checkout's
    # compose project. That is a control that does not apply, not an error.
    client.fragment.unlink()

    body = client.get("/api/minds/atlas/mounts").json()

    assert body["editable"] is False
    assert body["deployment"] == "container"
    assert "not defined by a compose file" in body["detail"]


# --- what an operator runs is not writable by a mind without the operator role (story 939) ---

def _a_checkout_inside_dev(client, monkeypatch):
    """The hive-mind checkout as the host names it (inside Dev), with what an operator
    runs in it, and Dev holding the edge repository's working copy."""
    monkeypatch.setenv("HIVE_MIND_PROJECT_PATH", "/host/Dev/hive_mind")
    checkout = client.dev / "hive_mind"
    (checkout / "scripts").mkdir(parents=True, exist_ok=True)
    (checkout / "installer").mkdir(exist_ok=True)
    (checkout / "docker-compose.yml").write_text("services: {}\n")
    (checkout / "tools" / "stateless" / "mind_mounts").mkdir(parents=True, exist_ok=True)
    (client.dev / "hive-edge-minds").mkdir(exist_ok=True)
    return checkout


def test_a_writable_grant_of_a_folder_an_operator_runs_is_refused_for_a_mind_without_the_operator_role(
        client, monkeypatch):
    _a_checkout_inside_dev(client, monkeypatch)
    client.roles["operator"] = False
    before = client.fragment.read_text()

    for inside in ("hive_mind/scripts", "hive_mind/installer", "hive-edge-minds"):
        response = _save(client, [{"root": "dev", "path": inside, "writable": True}])
        assert response.status_code == 403, (inside, response.json())
        assert "an operator runs or trusts" in response.json()["detail"]
    assert client.fragment.read_text() == before


def test_a_writable_grant_of_the_git_folder_is_refused_for_a_mind_without_the_operator_role(
        client, monkeypatch):
    checkout = _a_checkout_inside_dev(client, monkeypatch)
    (checkout / ".git" / "hooks").mkdir(parents=True)
    (checkout / ".git" / "objects").mkdir()
    client.roles["operator"] = False
    before = client.fragment.read_text()

    for inside in ("hive_mind/.git", "hive_mind/.git/hooks", "hive_mind/.git/objects"):
        response = _save(client, [{"root": "dev", "path": inside, "writable": True}])
        assert response.status_code == 403, (inside, response.json())
        assert "hive_mind/.git" in response.json()["detail"]
        detail = response.json()["detail"]
        assert "only by an operator on the host" in detail
        assert "operator role" not in detail
        # A read-only grant of these is refused by the name rule, so the message
        # must not offer read access.
        assert "read access" not in detail.lower()
        assert "read-only" not in detail.lower()
    for inside in ("hive_mind/.git", "hive_mind/.git/hooks", "hive_mind/.git/objects"):
        response = _save(client, [{"root": "dev", "path": inside, "writable": False}])
        assert response.status_code == 400, (inside, response.json())
    assert client.fragment.read_text() == before


def test_a_writable_grant_of_a_path_climbing_out_of_the_root_to_a_git_folder_is_refused_as_outside_not_as_protected(
        client, monkeypatch):
    _a_checkout_inside_dev(client, monkeypatch)
    client.roles["operator"] = False
    before = client.fragment.read_text()

    for asked in ("../../.git", "/etc/.git"):
        response = _save(client, [{"root": "dev", "path": asked, "writable": True}])
        assert response.status_code == 400, (asked, response.json())
        assert "protected" not in response.json()["detail"]
    assert client.fragment.read_text() == before


def test_a_writable_grant_of_a_folder_above_the_git_folder_gets_the_whole_git_folder_laid_over_read_only(
        client, monkeypatch):
    checkout = _a_checkout_inside_dev(client, monkeypatch)
    (checkout / ".git" / "hooks").mkdir(parents=True)
    client.roles["operator"] = False

    response = _save(client, [{"root": "dev", "path": "", "writable": True}])

    assert response.status_code == 200, response.json()
    volumes = _volumes(client)
    assert "${HOST_DEV_DIR}/hive_mind/.git:/mnt/dev/hive_mind/.git:ro" in volumes
    assert not [v for v in volumes if "/.git/" in v]


def test_a_read_only_grant_of_a_folder_an_operator_runs_is_still_given(client, monkeypatch):
    _a_checkout_inside_dev(client, monkeypatch)
    client.roles["operator"] = False

    response = _save(client, [{"root": "dev", "path": "hive_mind/scripts", "writable": False}])

    assert response.status_code == 200, response.json()


def test_a_writable_grant_of_a_folder_above_what_an_operator_runs_gets_it_laid_over_read_only(
        client, monkeypatch):
    _a_checkout_inside_dev(client, monkeypatch)
    client.roles["operator"] = False

    response = _save(client, [{"root": "dev", "path": "", "writable": True}])

    assert response.status_code == 200, response.json()
    volumes = _volumes(client)
    assert "${HOST_DEV_DIR}:/mnt/dev:rw" in volumes
    for over in ("hive_mind/scripts", "hive_mind/installer", "hive_mind/docker-compose.yml",
                 "hive_mind/tools/stateless/mind_mounts", "hive-edge-minds"):
        assert f"${{HOST_DEV_DIR}}/{over}:/mnt/dev/{over}:ro" in volumes, over


def test_a_mind_that_holds_the_operator_role_is_refused_nothing_and_gets_no_overlay(
        client, monkeypatch):
    _a_checkout_inside_dev(client, monkeypatch)

    response = _save(client, [{"root": "dev", "path": "", "writable": True}])

    assert response.status_code == 200, response.json()
    assert not [v for v in _volumes(client) if v.endswith(":ro") and "/scripts" in v]


def test_a_folder_that_is_not_on_the_list_is_still_writable_for_a_mind_without_the_operator_role(
        client, monkeypatch):
    _a_checkout_inside_dev(client, monkeypatch)
    client.roles["operator"] = False

    response = _save(client, [{"root": "dev", "path": "model-testing", "writable": True}])

    assert response.status_code == 200, response.json()
    assert "${HOST_DEV_DIR}/model-testing:/mnt/dev/model-testing:rw" in _volumes(client)


# --- the tools' source is never in a mind (story 891) ---------------------------

TOOLS_MASK = "/mnt/dev/hive_mind/modules/hive-tools:size=1k,mode=0"


def _checkout_inside_dev(monkeypatch):
    """Where the hive-mind checkout is, as the host names it: inside Dev."""
    monkeypatch.setenv("HIVE_MIND_PROJECT_PATH", "/host/Dev/hive_mind")


def _tmpfs(client):
    document = yaml.safe_load(client.fragment.read_text())
    return document["services"]["atlas"].get("tmpfs") or []


def test_giving_a_mind_the_dev_folder_hides_the_tools_source_inside_it(client, monkeypatch):
    _checkout_inside_dev(monkeypatch)
    (client.dev / "hive_mind" / "modules" / "hive-tools").mkdir(parents=True)

    response = _save(client, [{"root": "dev", "path": "", "writable": True}])

    assert response.status_code == 200, response.json()
    assert TOOLS_MASK in _tmpfs(client)
    assert "${HOST_DEV_DIR}:/mnt/dev:rw" in _volumes(client)


def test_giving_a_mind_the_hive_mind_checkout_hides_the_tools_source_inside_it(client, monkeypatch):
    _checkout_inside_dev(monkeypatch)
    (client.dev / "hive_mind" / "modules" / "hive-tools").mkdir(parents=True)

    response = _save(client, [{"root": "dev", "path": "hive_mind", "writable": True}])

    assert response.status_code == 200, response.json()
    assert "/mnt/dev/hive_mind/modules/hive-tools:size=1k,mode=0" in _tmpfs(client)


@pytest.mark.parametrize("path", ["hive_mind/modules/hive-tools", "hive_mind/modules/hive-tools/docs"])
def test_a_folder_that_is_the_tools_source_or_inside_it_cannot_be_given_to_a_mind(client, monkeypatch, path):
    _checkout_inside_dev(monkeypatch)
    folder = client.dev / path
    folder.mkdir(parents=True, exist_ok=True)
    before = client.fragment.read_text()

    response = _save(client, [{"root": "dev", "path": path, "writable": False}])

    assert response.status_code == 400, response.json()
    assert "Hive Tools source" in response.json()["detail"]
    assert client.fragment.read_text() == before


def test_a_folder_beside_the_tools_source_is_not_masked(client):
    (client.dev / "hive_mind" / "modules" / "hive-data").mkdir(parents=True)

    response = _save(client, [{"root": "dev", "path": "hive_mind/modules/hive-data", "writable": True}])

    assert response.status_code == 200, response.json()
    # Only the checkout the fragment already mounts at /usr/src/app is masked;
    # the folder granted under /mnt/dev needs no mask of its own.
    assert [e for e in _tmpfs(client) if "hive-tools" in e] == [
        "/usr/src/app/modules/hive-tools:size=1k,mode=0"]


def test_the_hiding_entry_is_written_once_and_removed_when_the_folder_is_taken_away(client, monkeypatch):
    _checkout_inside_dev(monkeypatch)
    (client.dev / "hive_mind" / "modules" / "hive-tools").mkdir(parents=True)
    rows = [{"root": "dev", "path": "", "writable": True}]
    assert _save(client, rows).status_code == 200
    assert _save(client, rows).status_code == 200

    assert _tmpfs(client).count(TOOLS_MASK) == 1

    assert _save(client, []).status_code == 200
    assert TOOLS_MASK not in _tmpfs(client)


def test_a_mind_whose_dev_root_is_not_set_is_refused_rather_than_left_unhidden(client, monkeypatch, tmp_path):
    env = tmp_path / "hive_mind.env"
    env.write_text("LUCENT_BEARER_TOKEN=x\n")
    monkeypatch.delenv("HOST_DEV_DIR", raising=False)
    monkeypatch.setattr(mind_mounts_module, "compose_variables", lambda path: None)
    monkeypatch.setattr(mind_mounts_module, "_host_value", lambda var, env_file: "")

    response = _save(client, [{"root": "dev", "path": "", "writable": True}])

    assert response.status_code == 400, response.json()
    assert "cannot tell where the tools' source sits" in response.json()["detail"]


def _as_the_console_writes_a_new_mind(client):
    """The mind's container file replaced by the one the console itself writes
    for a mind it creates (its lists sit at the depth of their own keys)."""
    import shutil
    shutil.rmtree(client.fragment.parents[1])
    configuration_data.scaffold_internal_mind(
        "atlas", mind_id="id-atlas", harness="claude_cli", provider="anthropic",
        default_model="claude-sonnet-5", owner="daniel")
    return client.fragment


def test_granting_the_modules_folder_to_a_newly_created_mind_is_saved_and_hides_the_tools_source_in_it(
        client, monkeypatch):
    _checkout_inside_dev(monkeypatch)
    (client.dev / "hive_mind" / "modules" / "hive-tools").mkdir(parents=True)
    _as_the_console_writes_a_new_mind(client)

    response = _save(client, [{"root": "dev", "path": "hive_mind/modules", "writable": False}])

    assert response.status_code == 200, response.json()
    assert "${HOST_DEV_DIR}/hive_mind/modules:/mnt/dev/modules:ro" in _volumes(client)
    assert "/mnt/dev/modules/hive-tools:size=1k,mode=0" in _tmpfs(client)
    # What the console laid over the mind's checkout and its temp folder stays.
    assert "/usr/src/app/modules/hive-tools:size=1k,mode=0" in _tmpfs(client)
    assert "/tmp" in _tmpfs(client)


def test_a_newly_created_mind_given_the_dev_folder_still_hides_the_tools_source(client, monkeypatch):
    _checkout_inside_dev(monkeypatch)
    (client.dev / "hive_mind" / "modules" / "hive-tools").mkdir(parents=True)
    _as_the_console_writes_a_new_mind(client)

    response = _save(client, [{"root": "dev", "path": "", "writable": True}])

    assert response.status_code == 200, response.json()
    assert TOOLS_MASK in _tmpfs(client)


IMAGE_MASK = "/usr/src/app/modules/hive-tools:size=1k,mode=0"


def _as_a_mind_laid_out_the_older_way(client):
    """The fragment the console wrote before lists sat at the depth of their
    keys: the tools' mask is already in it, under an indented tmpfs list."""
    client.fragment.write_text(FRAGMENT.replace(
        "      - ${HOST_PROJECT_DIR:-.}:/usr/src/app:ro\n", "      - ./checkout:/usr/src/app:ro\n").replace(
        "    restart: unless-stopped\n",
        "    tmpfs:\n      - /tmp:exec,mode=1777\n      - " + IMAGE_MASK + "\n"
        "    restart: unless-stopped\n"))


def test_a_mind_laid_out_the_older_way_keeps_its_empty_mount_over_the_tools_source_through_three_saves(client):
    _as_a_mind_laid_out_the_older_way(client)

    assert _save(client, [{"root": "dev", "path": "hive_mind", "writable": False}]).status_code == 200
    assert IMAGE_MASK in _tmpfs(client)
    assert _save(client, [{"root": "dev", "path": "hive_mind", "writable": False}]).status_code == 200
    assert IMAGE_MASK in _tmpfs(client)
    assert _save(client, []).status_code == 200

    assert _tmpfs(client).count(IMAGE_MASK) == 1
    assert "/tmp:exec,mode=1777" in _tmpfs(client)


def test_a_mind_laid_out_the_new_way_keeps_its_empty_mount_over_the_tools_source_through_three_saves(
        client, monkeypatch):
    _checkout_inside_dev(monkeypatch)
    (client.dev / "hive_mind" / "modules" / "hive-tools").mkdir(parents=True)
    _as_the_console_writes_a_new_mind(client)

    assert _save(client, [{"root": "dev", "path": "hive_mind/modules", "writable": False}]).status_code == 200
    assert _save(client, [{"root": "dev", "path": "hive_mind/modules", "writable": False}]).status_code == 200
    assert _save(client, []).status_code == 200

    assert _tmpfs(client).count(IMAGE_MASK) == 1
    assert "/tmp" in _tmpfs(client)


# --- review 887, J6: what a folder grant brings in with the checkout --------

def _a_checkout_with_secret_places(tmp_path, monkeypatch):
    """A real checkout the console can see, holding the three secret places
    no grant may bring into a mind."""
    dev = tmp_path / "host" / "Dev"
    checkout = dev / "hive_mind"
    (checkout / "nervous-system").mkdir(parents=True)
    (checkout / "data" / "keyring").mkdir(parents=True)
    (checkout / ".env").write_text("HIVE_PG_PASSWORD=x\n")
    (checkout / "nervous-system" / ".env").write_text("COMMS_BEARER_TOKEN=y\n")
    monkeypatch.setenv("HIVE_MIND_PROJECT_PATH", str(checkout))
    return dev, checkout


def test_a_folder_grant_hides_the_secret_places_it_brings_in(tmp_path, monkeypatch):
    """A grant of any kind — read-only included — that would bring the
    checkout's secret places into a mind masks them: the install's settings
    file, the gateway's own, and the shared keyring. The harm is a folder
    granted for work that happens to hold the checkout."""
    dev, checkout = _a_checkout_with_secret_places(tmp_path, monkeypatch)
    fragment = tmp_path / "minds" / "atlas" / "container" / "compose.yaml"
    fragment.parent.mkdir(parents=True)
    fragment.write_text(
        "services:\n  atlas:\n    volumes:\n      - /tmp\n"
        "    restart: unless-stopped\n")
    env_file = tmp_path / "hive.env"
    env_file.write_text(f"HOST_DEV_DIR={dev}\n")
    monkeypatch.setenv("MIND_MOUNT_ROOTS", json.dumps([{
        "key": "dev", "label": "Dev", "compose_var": "HOST_DEV_DIR",
        "console_path": str(dev), "container_root": "/mnt/dev"}]))
    monkeypatch.setenv("MIND_COMPOSE_TARGETS", json.dumps({
        "atlas": {"fragment": str(fragment), "project_path": str(checkout),
                  "service": "atlas", "env_file": str(env_file)}}))

    revision = mind_mounts_module.revision_of(fragment.read_text())
    mind_mounts_module.save_mounts(
        "atlas", [{"root": "dev", "path": "hive_mind", "writable": False}],
        revision, operator=False)

    text = fragment.read_text()
    assert "/dev/null:/mnt/dev/hive_mind/.env:ro" in text
    assert "/dev/null:/mnt/dev/hive_mind/nervous-system/.env:ro" in text
    assert (f"/mnt/dev/hive_mind/data/keyring:"
            f"{mind_mounts_module.MASK_OPTIONS}") in text
    # A second save keeps exactly one of each, and drops none of the grants.
    revision = mind_mounts_module.revision_of(text)
    mind_mounts_module.save_mounts(
        "atlas", [{"root": "dev", "path": "hive_mind", "writable": False}],
        revision, operator=False)
    text = fragment.read_text()
    assert text.count("/dev/null:/mnt/dev/hive_mind/.env:ro") == 1
    assert text.count(
        f"/mnt/dev/hive_mind/data/keyring:{mind_mounts_module.MASK_OPTIONS}") == 1


def test_a_grant_of_a_secret_place_itself_is_an_explicit_act_and_stands(
        tmp_path, monkeypatch):
    _a_checkout_with_secret_places(tmp_path, monkeypatch)
    tmpfs, binds = mind_mounts_module.required_secret_masks(
        ["${HOST_PROJECT_DIR:-.}/data/keyring:/usr/src/app/data/keyring:rw"],
        None)
    assert tmpfs == [] and binds == []


def test_a_read_only_grant_is_held_to_the_same_line(tmp_path, monkeypatch):
    _a_checkout_with_secret_places(tmp_path, monkeypatch)
    tmpfs, binds = mind_mounts_module.required_secret_masks(
        ["${HOST_PROJECT_DIR:-.}:/usr/src/app:ro"], None)
    assert "/dev/null:/usr/src/app/.env:ro" in binds
    assert "/dev/null:/usr/src/app/nervous-system/.env:ro" in binds
    assert f"/usr/src/app/data/keyring:{mind_mounts_module.MASK_OPTIONS}" in tmpfs


def test_a_backup_of_the_settings_file_at_the_root_is_masked_too(
        tmp_path, monkeypatch):
    """Review 887, minor on J6: the secret places were a fixed list, so a
    backup of the install's settings left at the checkout root — a
    ``.env.<when>`` file carrying the same database password — was never
    masked. The root is listed when the masks are written, so every
    ``.env``-prefixed file sitting there is masked the way ``.env`` is."""
    _dev, checkout = _a_checkout_with_secret_places(tmp_path, monkeypatch)
    (checkout / ".env.before-classifier-20261230T022816Z").write_text(
        "HIVE_PG_PASSWORD=x\n")
    tmpfs, binds = mind_mounts_module.required_secret_masks(
        ["${HOST_PROJECT_DIR:-.}:/usr/src/app:ro"], None)
    assert ("/dev/null:/usr/src/app/.env.before-classifier-20261230T022816Z:ro"
            in binds)
    assert "/dev/null:/usr/src/app/.env:ro" in binds


def test_a_backup_of_the_gateways_settings_file_is_masked_too(
        tmp_path, monkeypatch):
    """Review 887, N7: the gateway's settings file sits one folder down, and
    its backups carry the gateway's credentials. The listing that finds the
    root's backups reads the folders the settings files sit in, so a backup
    of ``nervous-system/.env`` left beside the file is masked the way the
    file itself is."""
    _dev, checkout = _a_checkout_with_secret_places(tmp_path, monkeypatch)
    (checkout / "nervous-system" / ".env.before-gateway-20261230T022816Z").write_text(
        "COMMS_BEARER_TOKEN=y\n")
    tmpfs, binds = mind_mounts_module.required_secret_masks(
        ["${HOST_PROJECT_DIR:-.}:/usr/src/app:ro"], None)
    assert ("/dev/null:/usr/src/app/nervous-system/.env.before-gateway-20261230T022816Z:ro"
            in binds)
    assert "/dev/null:/usr/src/app/nervous-system/.env:ro" in binds


def test_a_folder_that_cannot_be_read_says_so_and_masks_what_it_can(
        tmp_path, monkeypatch, caplog):
    """Review 887, N9, N12: a folder the masks cannot read no longer answers
    in silence, and no longer breaks the save. The gateway's folder cannot
    be read — injected as a failure at the filesystem boundary rather than a
    chmod 0o000, because chmod stops nobody who is root and the test must
    fail for the same reason on every host: the log says the folder could
    not be listed and what waits on it; the fixed place inside it is masked
    anyway, because a grant's contract is to hide it and the mask is laid at
    the container's own path from a source that always exists; the backup
    the listing could not name is not masked; and the readable root's
    backup still is."""
    import logging
    from pathlib import Path

    _dev, checkout = _a_checkout_with_secret_places(tmp_path, monkeypatch)
    (checkout / ".env.before-classifier-20261230T022816Z").write_text(
        "HIVE_PG_PASSWORD=x\n")
    (checkout / "nervous-system" / ".env.before-gateway-20261230T022816Z").write_text(
        "COMMS_BEARER_TOKEN=y\n")
    gateway_folder = checkout / "nervous-system"

    def _under_gateway(place) -> bool:
        here = str(place)
        return here == str(gateway_folder) or here.startswith(str(gateway_folder) + os.sep)

    real_iterdir, real_exists = Path.iterdir, Path.exists

    def _unreadable_iterdir(self):
        if _under_gateway(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_iterdir(self)

    def _unreadable_exists(self):
        if _under_gateway(self):
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self)

    monkeypatch.setattr(Path, "iterdir", _unreadable_iterdir)
    monkeypatch.setattr(Path, "exists", _unreadable_exists)
    with caplog.at_level(logging.ERROR, logger="hive-control-plane"):
        tmpfs, binds = mind_mounts_module.required_secret_masks(
            ["${HOST_PROJECT_DIR:-.}:/usr/src/app:ro"], None)

    listed = [r.getMessage() for r in caplog.records
              if "could not be listed" in r.getMessage()]
    assert len(listed) == 1, caplog.text
    assert "nervous-system" in listed[0], listed
    checked = [r.getMessage() for r in caplog.records
               if "could not be checked" in r.getMessage()]
    assert any("nervous-system/.env" in m for m in checked), caplog.text
    # The fixed place is masked anyway; the backup the listing could not
    # name is not; the readable root's backup still is.
    assert "/dev/null:/usr/src/app/nervous-system/.env:ro" in binds
    assert ("/dev/null:/usr/src/app/nervous-system/.env.before-gateway-20261230T022816Z:ro"
            not in binds)
    assert ("/dev/null:/usr/src/app/.env.before-classifier-20261230T022816Z:ro"
            in binds)


def test_the_console_and_gateway_code_is_not_writable_by_a_folder_grant(
        tmp_path, monkeypatch):
    """Review 887, J6: the console and the gateway run from this bind mount,
    so a mind given a writable folder that holds the checkout could edit the
    code they run — and that code holds every key."""
    checkout = tmp_path / "hive_mind"
    (checkout / "nervous-system").mkdir(parents=True)
    (checkout / "core").mkdir()
    (checkout / "modules" / "hive" / "src").mkdir(parents=True)
    monkeypatch.setenv("HIVE_MIND_PROJECT_PATH", str(checkout))
    for folder in ("nervous-system", "core", "modules/hive/src"):
        spec = f"${{HOST_PROJECT_DIR:-.}}/{folder}:/usr/src/app/{folder}:rw"
        assert mind_mounts_module.refuses_writable(spec, None) == folder
    # The whole checkout, writable, is not refused: the paths are laid over
    # read-only on top of it.
    assert mind_mounts_module.refuses_writable(
        "${HOST_PROJECT_DIR:-.}:/usr/src/app:rw", None) is None


def test_a_writable_grant_of_the_checkout_lays_the_three_over_read_only(
        tmp_path, monkeypatch):
    checkout = tmp_path / "hive_mind"
    (checkout / "nervous-system").mkdir(parents=True)
    (checkout / "core").mkdir()
    (checkout / "modules" / "hive" / "src").mkdir(parents=True)
    monkeypatch.setenv("HIVE_MIND_PROJECT_PATH", str(checkout))
    overlays = mind_mounts_module.required_overlays(
        ["${HOST_PROJECT_DIR:-.}:/usr/src/app:rw"], None)
    assert "${HOST_PROJECT_DIR:-.}/nervous-system:/usr/src/app/nervous-system:ro" in overlays
    assert "${HOST_PROJECT_DIR:-.}/core:/usr/src/app/core:ro" in overlays
    assert "${HOST_PROJECT_DIR:-.}/modules/hive/src:/usr/src/app/modules/hive/src:ro" in overlays
