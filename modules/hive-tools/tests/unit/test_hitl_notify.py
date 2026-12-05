"""The words of an approval notice (hitl.approval_notice)."""

from __future__ import annotations

import pytest

from hitl import approval_notice


def test_the_notice_names_the_call_the_mind_and_where_to_decide(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The notice says what is asked, who asked, and the hive site page that
    decides it. There is no button to press on chat."""
    monkeypatch.setenv("HIVE_SITE_PUBLIC_URL", "https://hive.example/")

    text = approval_notice("calendar_list_events", "ada", "req-abc-123")

    assert "List Events" in text
    assert "Requested by: ada" in text
    assert "https://hive.example/approvals/req-abc-123" in text
