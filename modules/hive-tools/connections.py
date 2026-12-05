"""A person's own Google and LinkedIn sign-ins, as the tools use them.

What is kept for a connection is the sign-in text the account handed back
when its person consented, in the same shape the tools have always read from a
file: Google's authorized-user JSON, and LinkedIn's token JSON. Nothing here
prints one, and no route of the tools answers with one.

Two things happen here and nowhere else: telling whether a sign-in is still
good, and renewing it. Renewing is done by `store.renewed_connection` under a
lock the database holds, so two minds of one person asking at the same moment
renew once.
"""

from __future__ import annotations

import json
import time
from typing import Any

from store import ConnectionStopped

LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"

#: How long Google, or LinkedIn, is given to answer a renewal.
RENEW_SECONDS = 15

#: How long before it runs out a LinkedIn sign-in is renewed.
LINKEDIN_RENEW_BEFORE_SECONDS = 60


class Unreachable(Exception):
    """The account could not be reached to renew a sign-in. Not a stopped
    connection: the sign-in may be fine, and nothing is marked."""


def parse(token: str) -> dict[str, Any]:
    info = json.loads(token)
    if not isinstance(info, dict):
        raise ValueError("the stored sign-in is not an object")
    return info


# ------------------------------------------------------------------ Google

def google_credentials(token: str, scopes: list[str]) -> Any:
    from google.oauth2.credentials import Credentials

    return Credentials.from_authorized_user_info(parse(token), scopes)


def google_is_fresh(row: dict[str, Any]) -> bool:
    """Whether the stored access can be used as it is. One with no access
    token or no expiry is not: google-auth reads a missing expiry as never
    expiring, which would send an empty token to Google."""
    try:
        info = parse(str(row["token"]))
        creds = google_credentials(str(row["token"]), [])
    except Exception:  # noqa: BLE001 - not readable is not fresh; renewal says why
        return False
    return bool(info.get("token")) and bool(info.get("expiry")) \
        and not creds.expired


def timed_request(session: Any = None) -> Any:
    """Google's transport for a renewal, giving up on Google after
    RENEW_SECONDS. The renewal runs under the database's lock inside a
    transaction, so a Google that hangs would otherwise hold both for
    google-auth's two minutes."""
    from google.auth.transport.requests import Request

    class _Timed(Request):
        def __call__(self, *args: Any, **kwargs: Any) -> Any:
            kwargs["timeout"] = RENEW_SECONDS
            return super().__call__(*args, **kwargs)

    return _Timed(session=session)


async def renew_google(row: dict[str, Any]) -> str:
    """The renewed Google sign-in, as text. Google answering that the
    renewal token is no good (withdrawn, or expired) stops the connection;
    Google not answering does not."""
    import asyncio

    from google.auth.exceptions import RefreshError, TransportError

    try:
        creds = google_credentials(str(row["token"]), [])
    except Exception as exc:  # noqa: BLE001
        raise ConnectionStopped(
            "the stored Google sign-in cannot be read") from exc
    if not creds.refresh_token:
        raise ConnectionStopped("Google gave no way to renew it")
    try:
        await asyncio.to_thread(creds.refresh, timed_request())
    except RefreshError as exc:
        # Only Google saying the grant itself is no good stops a connection.
        # A busy or failing Google is not the person's doing and is retried.
        if "invalid_grant" in str(exc) or "invalid_client" in str(exc):
            raise ConnectionStopped(
                "Google refused to renew it, so the access was withdrawn or "
                "has expired") from exc
        raise Unreachable("Google could not renew it just now") from exc
    except TransportError as exc:
        raise Unreachable("Google could not be reached") from exc
    return creds.to_json()


# ---------------------------------------------------------------- LinkedIn

def linkedin_is_fresh(row: dict[str, Any], now: float | None = None) -> bool:
    try:
        info = parse(str(row["token"]))
    except Exception:  # noqa: BLE001
        return False
    moment = time.time() if now is None else now
    try:
        return float(info.get("expires_at") or 0) > moment + LINKEDIN_RENEW_BEFORE_SECONDS
    except (TypeError, ValueError):
        return False


async def renew_linkedin(row: dict[str, Any]) -> str:
    """The renewed LinkedIn sign-in, as text. LinkedIn hands back a new
    renewal token with each renewal and the old one stops working, which is
    why this runs under a lock and the result is kept before anyone else
    reads it."""
    import httpx

    try:
        info = parse(str(row["token"]))
    except Exception as exc:  # noqa: BLE001
        raise ConnectionStopped(
            "the stored LinkedIn sign-in cannot be read") from exc
    refresh = info.get("refresh_token")
    if not refresh:
        raise ConnectionStopped(
            "its access has run out and LinkedIn gave no way to renew it")
    try:
        async with httpx.AsyncClient(timeout=RENEW_SECONDS) as client:
            resp = await client.post(
                LINKEDIN_TOKEN_URL,
                data={"grant_type": "refresh_token", "refresh_token": refresh,
                      "client_id": info.get("client_id"),
                      "client_secret": info.get("client_secret")},
                headers={"Content-Type": "application/x-www-form-urlencoded"})
    except httpx.HTTPError as exc:
        raise Unreachable("LinkedIn could not be reached") from exc
    if resp.status_code in (400, 401, 403):
        raise ConnectionStopped(
            f"LinkedIn refused to renew it ({resp.status_code}), so the "
            "access was withdrawn or has expired")
    if resp.status_code != 200:
        raise Unreachable(f"LinkedIn answered {resp.status_code} to the renewal")
    data = _safe_json(resp)
    access = data.get("access_token") if isinstance(data, dict) else None
    expires_in = _seconds_left(data.get("expires_in") if isinstance(data, dict) else None)
    if not (isinstance(access, str) and access.strip()):
        newer = data.get("refresh_token") if isinstance(data, dict) else None
        if newer and newer != refresh:
            # LinkedIn spent the old renewal token and handed back a new one
            # in an answer that cannot be used: nothing can renew it now.
            raise ConnectionStopped(
                "LinkedIn renewed it but its answer could not be read, so "
                "the old sign-in no longer works")
        raise Unreachable("LinkedIn's answer to the renewal could not be read")
    now = int(time.time())
    info["access_token"] = access
    info["expires_at"] = now + expires_in
    if data.get("refresh_token"):
        info["refresh_token"] = data["refresh_token"]
    return json.dumps(info)


def _seconds_left(raw: Any) -> int:
    """How long a renewed LinkedIn access lasts. An answer that gives none, or
    one that cannot be read as a positive number of seconds, is given an hour
    rather than thrown away with the new renewal token it came with, and the
    guess is logged as a warning. A given lifetime is kept between two minutes
    and the sixty days LinkedIn grants."""
    import logging

    try:
        seconds = None if raw is None or isinstance(raw, bool) else int(float(raw))
    except (TypeError, ValueError, OverflowError):
        seconds = None
    if seconds is None or seconds <= 0:
        logging.getLogger(__name__).warning(
            "LinkedIn's renewal gave no usable lifetime (%r); keeping the new "
            "sign-in for an hour", raw)
        return 3600
    return max(120, min(seconds, 5184000))


def _safe_json(resp: Any) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


FRESH = {"gmail": google_is_fresh, "calendar": google_is_fresh,
         "linkedin": linkedin_is_fresh}
RENEW = {"gmail": renew_google, "calendar": renew_google,
         "linkedin": renew_linkedin}
