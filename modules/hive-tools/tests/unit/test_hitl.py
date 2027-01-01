"""Tests for HITL gate dependency."""

from __future__ import annotations

import time
import uuid

import pytest
from tests.scratch import RawSQL


async def test_hitl_gate_mode_off_passes_through(db_conn: RawSQL) -> None:
    from hitl import _check_hitl

    # A setting row saying "off" is a decision the gate honours.
    db_conn.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?)",
        ("calendar_list_events", "off"),
    )
    db_conn.commit()
    result = await _check_hitl("calendar_list_events", "ada")
    assert result == "ada"


async def test_hitl_gate_mode_on_records_the_request_and_refuses_when_nobody_decides(
    db_conn: RawSQL,
) -> None:
    from hitl import HITLRefused, _check_hitl

    db_conn.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?)",
        ("gmail_send_email", "on"),
    )
    db_conn.commit()

    with pytest.raises(HITLRefused) as exc_info:
        await _check_hitl("gmail_send_email", "ada")

    assert exc_info.value.request_id is not None
    uuid.UUID(exc_info.value.request_id)  # must be valid UUID


async def test_hitl_gate_mode_sudo_with_valid_grant_passes_through(
    db_conn: RawSQL,
) -> None:
    from hitl import _check_hitl

    db_conn.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?)",
        ("browser_navigate", "sudo"),
    )
    now = int(time.time())
    db_conn.execute(
        "INSERT INTO sudo_grants (tool_name, caller_mind, granted_at, expires_at) VALUES (?, ?, ?, ?)",
        ("browser_navigate", "ada", now, now + 900),
    )
    db_conn.commit()

    result = await _check_hitl("browser_navigate", "ada")
    assert result == "ada"


async def test_hitl_gate_mode_sudo_without_grant_creates_request(
    db_conn: RawSQL,
) -> None:
    from hitl import HITLRefused, _check_hitl

    db_conn.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?)",
        ("browser_navigate", "sudo"),
    )
    db_conn.commit()

    with pytest.raises(HITLRefused):
        await _check_hitl("browser_navigate", "ada")


async def test_hitl_gate_mode_sudo_with_expired_grant_creates_request(
    db_conn: RawSQL,
) -> None:
    from hitl import HITLRefused, _check_hitl

    db_conn.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?)",
        ("browser_navigate", "sudo"),
    )
    now = int(time.time())
    db_conn.execute(
        "INSERT INTO sudo_grants (tool_name, caller_mind, granted_at, expires_at) VALUES (?, ?, ?, ?)",
        ("browser_navigate", "ada", now - 1000, now - 100),
    )
    db_conn.commit()

    with pytest.raises(HITLRefused):
        await _check_hitl("browser_navigate", "ada")


async def test_hitl_gate_no_setting_row_refuses_the_call(
        db_conn: RawSQL) -> None:
    """Review 887, minor: a gate with no setting row used to let the call
    through, so a deleted row — or a seed that failed — left the gated tools
    with no approval at all. The gate fails closed and says so."""
    from fastapi import HTTPException

    from hitl import _check_hitl

    with pytest.raises(HTTPException) as caught:
        await _check_hitl("nonexistent_tool", "ada")

    assert caught.value.status_code == 503


async def test_hitl_request_has_uuid_id(db_conn: RawSQL) -> None:
    from hitl import HITLRefused, _check_hitl

    db_conn.execute(
        "INSERT INTO tool_hitl_settings (tool_name, mode) VALUES (?, ?)",
        ("test_tool", "on"),
    )
    db_conn.commit()

    with pytest.raises(HITLRefused) as exc_info:
        await _check_hitl("test_tool", "ada")

    uuid.UUID(exc_info.value.request_id)
