"""API tests for Docker Ops endpoints."""

from __future__ import annotations

from collections.abc import Generator

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.scratch import generate_token
from tests.scratch import db, run


@pytest.fixture()
def app(tmp_path: Path) -> FastAPI:
    from server import create_app

    return create_app()


@pytest.fixture()
def client(app: FastAPI) -> Generator[TestClient, None, None]:
    # Entered, not merely constructed: the store opens in the app's
    # lifespan, and a client that never enters it is an app whose database
    # was never opened.
    with TestClient(app, raise_server_exceptions=False) as entered:
        yield entered


@pytest.fixture()
def auth_header(client: TestClient) -> dict[str, str]:
    raw = run(generate_token("ada"))
    return {"Authorization": f"Bearer {raw}"}


def test_docker_status_requires_auth(client: TestClient) -> None:
    resp = client.get("/docker/status?project=hive_mind")
    assert resp.status_code == 401


def test_docker_compose_up_hitl_on_refuses_when_nobody_approves(
    app: FastAPI,
    client: TestClient,
    auth_header: dict[str, str],
    tmp_path,
) -> None:
    db.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?) "
        "ON CONFLICT (tool_name) DO UPDATE SET mode = excluded.mode, "
        "sudo_timeout_minutes = excluded.sudo_timeout_minutes",
        ("docker_compose_up", "on"),
    )
    db.commit()

    # The path must be a real directory or _validate_path short-circuits before HITL.
    resp = client.post(
        f"/docker/up?path={tmp_path}",
        headers=auth_header,
    )
    assert resp.status_code == 408


@patch("tools.docker_ops._run_subprocess")
def test_docker_compose_logs_returns_output(
    mock_run: MagicMock,
    client: TestClient,
    auth_header: dict[str, str],
    tmp_path,
) -> None:
    mock_run.return_value = (0, "log line 1\nlog line 2", "")
    resp = client.get(f"/docker/logs?path={tmp_path}", headers=auth_header)
    assert resp.status_code == 200


def test_docker_invalid_project_returns_error(
    client: TestClient,
    auth_header: dict[str, str],
) -> None:
    resp = client.get("/docker/status?path=/no/such/path/xyz", headers=auth_header)
    assert resp.status_code == 200
    data = resp.json()
    assert "error" in data


@patch("tools.docker_ops._run_subprocess")
def test_docker_list_containers_returns_array(
    mock_run: MagicMock,
    client: TestClient,
    auth_header: dict[str, str],
) -> None:
    mock_run.return_value = (0, '{"Names":"test","Image":"img","State":"running","Status":"Up","Ports":""}\n', "")
    resp = client.get("/docker/containers", headers=auth_header)
    assert resp.status_code == 200
    data = resp.json()
    assert "containers" in data


@patch("tools.docker_ops._run_subprocess")
def test_docker_list_networks_returns_array(
    mock_run: MagicMock,
    client: TestClient,
    auth_header: dict[str, str],
) -> None:
    mock_run.return_value = (0, '{"Name":"bridge","Driver":"bridge","Scope":"local"}\n', "")
    resp = client.get("/docker/networks", headers=auth_header)
    assert resp.status_code == 200
    data = resp.json()
    assert "networks" in data


def test_a_gated_call_whose_body_cannot_be_stored_is_refused(
    app: FastAPI,
    client: TestClient,
    auth_header: dict[str, str],
    tmp_path,
) -> None:
    """A NUL byte is valid UTF-8, so `errors="replace"` leaves it alone.
    SQLite stored it and Postgres refuses it outright, so the same gated call
    was queued on one store and 500ed on the other with no approval row and
    no notification. Refused here instead, because a body stored with the NUL
    taken out would show a different call than the one approved."""
    db.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?) "
        "ON CONFLICT (tool_name) DO UPDATE SET mode = excluded.mode, "
        "sudo_timeout_minutes = excluded.sudo_timeout_minutes",
        ("docker_compose_up", "on"))
    db.commit()

    resp = client.post(
        f"/docker/up?path={tmp_path}",
        content=b'{"service": "a\x00b"}',
        headers={**auth_header, "Content-Type": "application/json"},
    )

    assert resp.status_code == 400
    assert "NUL" in resp.json()["error"]
    # Nothing recorded, so nothing is waiting on a person for a call that
    # cannot be shown as it was.
    assert db.execute(
        "SELECT count(*) AS c FROM hitl_requests").fetchone()["c"] == 0


def test_a_body_with_invalid_utf8_is_still_gated_and_recorded(
    app: FastAPI,
    client: TestClient,
    auth_header: dict[str, str],
    tmp_path,
) -> None:
    """Only the NUL is refused. Invalid UTF-8 has always been recorded with
    the replacement character and is still gated, so the refusal is as narrow
    as the thing the database cannot hold."""
    db.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?) "
        "ON CONFLICT (tool_name) DO UPDATE SET mode = excluded.mode, "
        "sudo_timeout_minutes = excluded.sudo_timeout_minutes",
        ("docker_compose_up", "on"))
    db.commit()

    resp = client.post(
        f"/docker/up?path={tmp_path}",
        content=b'{"service": "\xff\xfe"}',
        headers={**auth_header, "Content-Type": "application/json"},
    )

    assert resp.status_code == 408
    assert db.execute(
        "SELECT count(*) AS c FROM hitl_requests").fetchone()["c"] == 1


def test_mutating_a_blocked_project_is_refused_not_a_fault(
    client: TestClient,
    auth_header: dict[str, str],
) -> None:
    """`docker compose up` on hive-tools' own directory is the service
    restarting itself mid-request. It answered `500 Internal Server Error`,
    because the handler written for it imported a class that did not exist
    and the import sat inside `except ImportError: pass` - so the handler was
    silently never registered."""
    resp = client.post(
        "/docker/up?path=/srv/hive-tools",
        headers=auth_header,
    )

    assert resp.status_code == 403
    assert "blocked" in resp.json()["error"]


# --- Feature 834, story 1183: a person who is not an administrator restarts
# --- the container of a mind they own without waiting for anyone's approval,
# --- and the same person's ask for any other container is refused at the
# --- tools' own door, told why, in plain words (requirements 76 to 78;
# --- behaviour B35). Whose mind it is comes from the hive's record of owners,
# --- read at the moment of the request.

import asyncio
import json
import time

from fastapi.responses import JSONResponse

from hive_data import core
from tests.scratch import a_minds_key, generate_person_key
import store


def _set_mode(tool_name: str, mode: str) -> None:
    db.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?) "
        "ON CONFLICT (tool_name) DO UPDATE SET mode = excluded.mode, "
        "sudo_timeout_minutes = excluded.sudo_timeout_minutes",
        (tool_name, mode))
    db.commit()


def _pending_requests() -> int:
    return db.execute(
        "SELECT count(*) AS c FROM hitl_requests").fetchone()["c"]


@patch("tools.docker_ops._run_subprocess")
def test_a_person_who_is_not_an_administrator_restarts_their_own_mind_without_waiting_for_an_approval(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    """Daniel's yes of 2 January 2027: the plain restart of one's own mind
    happens without waiting for anyone's approval — with the approval mode on,
    as it ships."""
    _set_mode("docker_compose_restart", "on")
    run(a_minds_key("ada", "daniel", connect=False))
    person_key = run(generate_person_key("daniel"))
    mock_run.return_value = (0, "", "")

    resp = client.post(
        f"/docker/restart?path={tmp_path}&service=ada",
        headers={"Authorization": f"Bearer {person_key}"},
    )

    assert resp.status_code == 200, resp.text
    assert mock_run.called
    # No approval was raised: the restart did not wait for a person's yes.
    assert _pending_requests() == 0


@patch("tools.docker_ops._run_subprocess")
def test_the_same_person_asking_to_restart_another_persons_mind_is_refused_and_told_why(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    run(a_minds_key("torq", "eryka", connect=False))
    person_key = run(generate_person_key("daniel"))

    resp = client.post(
        f"/docker/restart?path={tmp_path}&service=torq",
        headers={"Authorization": f"Bearer {person_key}"},
    )

    assert resp.status_code == 403
    said = resp.json()["error"]
    assert "belongs to eryka" in said
    assert "not yours to restart" in said
    assert not mock_run.called


@patch("tools.docker_ops._run_subprocess")
def test_a_person_who_is_not_an_administrator_asking_to_restart_the_whole_project_is_refused(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    person_key = run(generate_person_key("daniel"))

    resp = client.post(
        f"/docker/restart?path={tmp_path}",
        headers={"Authorization": f"Bearer {person_key}"},
    )

    assert resp.status_code == 403
    assert "names no mind" in resp.json()["error"]
    assert not mock_run.called


@patch("tools.docker_ops._run_subprocess")
def test_a_person_who_is_not_an_administrator_asking_to_restart_a_container_that_is_not_a_mind_is_refused(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    """The gateway, the hive site, the memory store, the tools, the proxy:
    containers that are not a mind are an administrator's."""
    person_key = run(generate_person_key("daniel"))

    resp = client.post(
        f"/docker/restart?path={tmp_path}&service=gateway",
        headers={"Authorization": f"Bearer {person_key}"},
    )

    assert resp.status_code == 403
    said = resp.json()["error"]
    assert "gateway is not a mind of the hive" in said
    assert not mock_run.called


@patch("tools.docker_ops._run_subprocess")
def test_a_person_who_is_not_an_administrator_rebuilding_their_own_mind_keeps_the_approval_it_needs_today(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    """The site's restart rebuilds the container by another route when a
    changed address is waiting; that route keeps whatever approval it needs
    today — for their own mind only."""
    _set_mode("docker_compose_up", "on")
    run(a_minds_key("ada", "daniel", connect=False))
    person_key = run(generate_person_key("daniel"))

    resp = client.post(
        f"/docker/up?path={tmp_path}&service=ada",
        headers={"Authorization": f"Bearer {person_key}"},
    )

    # Held for the approval the route needs, then refused at the wait's end —
    # not refused at the door, and not run.
    assert resp.status_code == 408, resp.text
    assert not mock_run.called
    assert _pending_requests() == 1


@patch("tools.docker_ops._run_subprocess")
def test_an_administrator_restarts_any_mind_as_today(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    run(a_minds_key("torq", "eryka", connect=False))
    admin_key = run(generate_person_key("mordecai", admin=True))

    # With the approval on, an administrator's ask waits on it as today — it
    # is not refused at the door for the mind not being theirs.
    _set_mode("docker_compose_restart", "on")
    held = client.post(
        f"/docker/restart?path={tmp_path}&service=torq",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert held.status_code == 408, held.text
    assert not mock_run.called

    # With the approval off, it runs as today.
    _set_mode("docker_compose_restart", "off")
    mock_run.return_value = (0, "", "")
    ran = client.post(
        f"/docker/restart?path={tmp_path}&service=torq",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert ran.status_code == 200, ran.text
    assert mock_run.called


@patch("tools.docker_ops._run_subprocess")
def test_a_minds_own_key_gains_nothing_from_the_plain_restart(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    """A mind's key is unchanged by this story: a mind of someone who is not
    an administrator is still refused on these routes, and an administrator's
    mind's key still restarts as today."""
    _set_mode("docker_compose_restart", "off")
    mock_run.return_value = (0, "", "")
    stranger_mind_key = run(a_minds_key("hex", "hexowner", connect=False))
    refused = client.post(
        f"/docker/restart?path={tmp_path}&service=hex",
        headers={"Authorization": f"Bearer {stranger_mind_key}"},
    )
    assert refused.status_code == 403
    assert "who is not an administrator" in refused.json()["detail"]

    admin_mind_key = run(a_minds_key("ada2", "mordecai2", admin=True,
                                     connect=False))
    ran = client.post(
        f"/docker/restart?path={tmp_path}&service=ada2",
        headers={"Authorization": f"Bearer {admin_mind_key}"},
    )
    assert ran.status_code == 200, ran.text
    assert mock_run.called


@patch("tools.docker_ops._run_subprocess")
def test_a_restart_refused_at_the_door_says_why_and_runs_nothing_when_the_record_cannot_be_read(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
    monkeypatch,
) -> None:
    """Fail closed, said why: the record of owners unreadable is a refusal in
    plain words, and nothing runs."""
    run(a_minds_key("ada", "daniel", connect=False))
    person_key = run(generate_person_key("daniel"))

    async def unreadable(name):
        raise RuntimeError("the database did not answer")

    monkeypatch.setattr(store, "mind_owner", unreadable)
    resp = client.post(
        f"/docker/restart?path={tmp_path}&service=ada",
        headers={"Authorization": f"Bearer {person_key}"},
    )
    assert resp.status_code == 503
    assert "could not read whose mind ada" in resp.json()["error"]


async def test_a_second_restart_asked_while_one_is_under_way_is_answered_plainly_and_not_run_twice(
    tmp_path, monkeypatch
) -> None:
    from tools.docker_ops import compose_restart

    calls: list[list[str]] = []

    def slow(cmd, cwd=None, timeout=None):
        calls.append(cmd)
        time.sleep(0.25)
        return 0, "", ""

    monkeypatch.setattr("tools.docker_ops._run_subprocess", slow)
    answers = await asyncio.gather(
        compose_restart(path=str(tmp_path), service="ada", caller="daniel"),
        compose_restart(path=str(tmp_path), service="ada", caller="daniel"),
    )
    ran = [a for a in answers if isinstance(a, dict)]
    refused = [a for a in answers if isinstance(a, JSONResponse)]
    assert len(calls) == 1
    assert len(ran) == 1 and ran[0]["status"] == "success"
    assert len(refused) == 1 and refused[0].status_code == 403
    said = json.loads(refused[0].body)
    assert "already under way" in said["error"]
    assert "this second one was not run" in said["error"]


@patch("tools.docker_ops._run_subprocess")
def test_whose_mind_it_is_is_read_when_the_restart_is_carried_out(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    """A mind moved to another owner between two asks is judged by the record
    at the second ask's moment, not by the first's."""
    _set_mode("docker_compose_restart", "on")
    run(a_minds_key("ada", "daniel", connect=False))
    person_key = run(generate_person_key("daniel"))
    mock_run.return_value = (0, "", "")

    first = client.post(
        f"/docker/restart?path={tmp_path}&service=ada",
        headers={"Authorization": f"Bearer {person_key}"},
    )
    assert first.status_code == 200, first.text

    now = time.time()
    run(core.upsert_mind(
        mind_id="ada-id", name="ada", gateway_url="http://ada:8420",
        model="m", harness="h", registered_at=now, last_seen=now,
        owner="eryka"))

    second = client.post(
        f"/docker/restart?path={tmp_path}&service=ada",
        headers={"Authorization": f"Bearer {person_key}"},
    )
    assert second.status_code == 403
    assert "belongs to eryka" in second.json()["error"]
    assert mock_run.call_count == 1


@patch("tools.docker_ops._run_subprocess")
def test_a_mind_with_no_owner_is_nobody_s_to_restart_but_an_administrators(
    mock_run: MagicMock,
    client: TestClient,
    tmp_path,
) -> None:
    now = time.time()
    run(core.upsert_mind(
        mind_id="orphan-id", name="orphan", gateway_url="http://orphan:8420",
        model="m", harness="h", registered_at=now, last_seen=now, owner=""))
    person_key = run(generate_person_key("daniel"))
    admin_key = run(generate_person_key("mordecai", admin=True))
    _set_mode("docker_compose_restart", "off")
    mock_run.return_value = (0, "", "")

    refused = client.post(
        f"/docker/restart?path={tmp_path}&service=orphan",
        headers={"Authorization": f"Bearer {person_key}"},
    )
    assert refused.status_code == 403
    assert "no owner recorded" in refused.json()["error"]

    ran = client.post(
        f"/docker/restart?path={tmp_path}&service=orphan",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert ran.status_code == 200, ran.text
    assert mock_run.called
