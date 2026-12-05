"""A connection held open on a mind's key is closed once that key is cut off
or replaced (feature 834, requirement 3: refused on the very next request, so
a connection already open must not outlive the key).

The real caller resolution and the real watcher run; only the credential
store, where the process stops being ours, is a stand-in holding one key.
"""
from __future__ import annotations

import asyncio

from comms import user_access

KEY = "mind-key-for-the-watch-0123456789"  # secret-guard: allow


class _Store:
    def __init__(self) -> None:
        self.live = {user_access.digest(KEY)}

    async def credential_for_token(self, token_sha: str):
        if token_sha not in self.live:
            return None
        return {"holder": "ada", "username": "daniel", "role": "mind", "ends_at": None}


def test_a_connection_open_on_a_mind_key_is_closed_when_the_key_is_cut_off(monkeypatch):
    store = _Store()
    monkeypatch.setattr(user_access.core, "credential_for_token", store.credential_for_token)
    monkeypatch.setenv("COMMS_SIGN_IN_RECHECK_SECONDS", "0.02")

    async def scenario() -> bool:
        caller = await user_access.resolve_caller(KEY)
        assert caller.role == user_access.MIND
        watcher = asyncio.ensure_future(user_access.watch_sign_in(caller))
        await asyncio.sleep(0.1)
        still_open = not watcher.done()
        store.live.clear()
        await asyncio.wait_for(watcher, timeout=2)
        return still_open

    assert asyncio.run(scenario()) is True
