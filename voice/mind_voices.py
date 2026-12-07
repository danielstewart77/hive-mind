"""Which voice a mind speaks in, resolved from the mind's own record.

A mind's voice used to live in `KOKORO_VOICE_MAP`, a JSON blob in this
container's environment read once at startup. That put a per-mind setting in a
shared service's environment: changing one mind's voice meant editing compose
and restarting a container that reloads a speech model, which is why no mind's
voice was ever changed after install.

`runtime.yaml` is the durable truth about a mind and the broker row is a cache
of it, exactly as for the model. So the voice travels the path the model
already travels — the mind registers it on every boot, and this server reads
the cache. A change takes effect on the next spoken sentence.

The environment map is still honoured underneath, for a mind running code that
predates the field. The record wins when both have an answer: the map is a
fallback, not a competing source of truth.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request

log = logging.getLogger(__name__)

#: How long one listing is reused. Short, because an operator who has just
#: changed a voice on the console is about to test it; long enough that a
#: sentence of speech does not cost an HTTP round trip per call.
DEFAULT_TTL_SECONDS = 30.0


def _read_listing(url: str, token: str, timeout: float) -> list[dict]:
    """The one reading of the gateway's mind listing, shared with the surfaces:
    the same request the bots make to resolve a voice server, not a second copy.

    Imported when a listing is asked for, not when this module loads, so an
    image that was not rebuilt still reaches the start-up version check and
    refuses there with its own message; a missing package here is raised to
    the caller, which logs it at ERROR.
    """
    from hive_surfaces.voice_routing import fetch_minds
    return fetch_minds(url, token, timeout)


def voice_index(rows: list[dict]) -> dict[str, str]:
    """`{name or uuid -> voice}` for every mind that has named one.

    Both keys, because a caller may address a mind either way: the surfaces
    send a UUID and a person typing into a tool sends a short name. A row with
    no voice contributes nothing rather than an empty string, so a mind that
    has chosen none falls through to the default instead of being resolved to
    the empty voice.
    """
    index: dict[str, str] = {}
    for row in rows:
        voice = str(row.get("voice") or "").strip()
        if not voice:
            continue
        for key in (row.get("name"), row.get("id"), row.get("mind_id")):
            key = str(key or "").strip()
            if key:
                index[key] = voice
    return index


def name_index(rows: list[dict]) -> dict[str, str]:
    """`{uuid -> short name}` for every mind the gateway knows.

    The broker's listing is the only place that knows this for every mind.
    The on-disk scan it supplements can only see minds whose `runtime.yaml`
    lives under this server's own `minds/` — which excludes every edge
    install, whose file lives in its own checkout on its own machine. A clip
    directory can still sit here for such a mind, holding recordings the
    server is expected to speak from, with nothing locally to map the UUID
    its surface sends onto the directory those recordings are in.
    """
    index: dict[str, str] = {}
    for row in rows:
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        for key in (row.get("id"), row.get("mind_id")):
            key = str(key or "").strip()
            if key:
                index[key] = name
    return index


def _describe_listing_failure(exc: Exception, key_sent: bool = True) -> str:
    """Why the listing could not be read, as a person would say it."""
    code = getattr(exc, "code", None)
    if code in (401, 403) and not key_sent:
        return (f"the gateway refused a request that carried no key (HTTP {code}), "
                "so that caller's minds are spoken in the default voice until "
                "the request carries a key the gateway accepts")
    if code in (401, 403):
        return (f"the gateway refused the key of the caller whose request asked for the "
                f"listing (HTTP {code}), so that caller's minds are spoken in the "
                "default voice until the key is accepted")
    return (f"the gateway's mind listing could not be read ({type(exc).__name__}: {exc}), "
            "so minds are spoken in the default voice until it can be")


class MindVoiceResolver:
    """Resolves a voice_id to a voice name, record first.

    Never raises. A gateway that cannot be reached costs one sentence the voice
    its mind picked, which is a wrong-sounding reply; raising would cost every
    caller its reply entirely.
    """

    def __init__(
        self,
        comms_url: str,
        token: str,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        timeout: float = 3.0,
        fetch=_read_listing,
        clock=time.monotonic,
    ) -> None:
        self._url = comms_url or ""
        # No credential of its own: the key of whoever is asking now, as a value
        # or a function read at each request. The gateway recognises that key
        # from the one record and answers as it would that caller.
        self._token = token or ""
        self._ttl = ttl_seconds
        self._timeout = timeout
        self._fetch = fetch
        self._clock = clock
        # One reading per asking key: what a person's key lists is theirs.
        self._held: dict[str, tuple[float, dict[str, str], dict[str, str]]] = {}
        self._token_now = ""

    def _index_now(self) -> dict[str, str]:
        if not self._url:
            return {}
        token = self._token() if callable(self._token) else self._token
        self._token_now = token or ""
        now = self._clock()
        held = self._held.get(self._token_now)
        if held is not None and now - held[0] < self._ttl:
            return held[1]
        try:
            rows = self._fetch(self._url, self._token_now, self._timeout)
        except Exception as exc:
            # Logged at ERROR on every failed read, once per asking key per TTL.
            # There is no shared field to show it on: one caller's good read
            # would clear another caller's refusal.
            log.error("mind voice listing unreadable: %s", _describe_listing_failure(exc, bool(self._token_now)))
            # Keep whatever was last known and try again after the TTL rather
            # than hammering a gateway that is down once per spoken sentence.
            old = held[1:] if held else ({}, {})
            self._held[self._token_now] = (now, *old)
            return old[0]
        index, names = voice_index(rows), name_index(rows)
        self._held[self._token_now] = (now, index, names)
        return index

    def short_name(self, voice_id: str) -> str:
        """This mind's short name, for a caller holding only its UUID."""
        key = str(voice_id or "").strip()
        if not key:
            return ""
        self._index_now()
        held = self._held.get(self._token_now)
        return held[2].get(key, "") if held else ""

    def resolve(
        self, voice_id: str, *, env_map: dict[str, str], default: str
    ) -> str:
        """The voice `voice_id` should be spoken in."""
        key = str(voice_id or "").strip()
        if key:
            from_record = self._index_now().get(key)
            if from_record:
                return from_record
            from_env = (env_map or {}).get(key)
            if from_env:
                return from_env
        return default
