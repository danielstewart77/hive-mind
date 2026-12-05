"""A person's own Google and LinkedIn, connected on the hive site.

Each person signs in to Google or LinkedIn here, as themselves, and what the
account hands back is kept for that person alone in `tools.connections`: the
hive's database, which no mind's container is given, in a column no listing
returns. The tools read it to act as that person for that person's minds.
This module knows the two providers' sign-in steps and nothing of the tools.

Which person a connection is for is decided twice, and both must agree: the
person signed in when they pressed Connect, written into the signed flow
cookie the browser carries to the provider and back, and the person signed in
when the provider sends them back. A callback arriving in another person's
browser, or after another person signed in, connects nothing.

Configuration, all environment (the operator registers the application with
Google and with LinkedIn, board item 977; none of it is code):

    HIVE_GOOGLE_CLIENT_ID      HIVE_GOOGLE_CLIENT_SECRET      HIVE_GOOGLE_REDIRECT_URL
    HIVE_LINKEDIN_CLIENT_ID    HIVE_LINKEDIN_CLIENT_SECRET    HIVE_LINKEDIN_REDIRECT_URL

The redirect URL is `https://<this site>/connections/<google|linkedin>/callback`.
A provider with any of the three missing is shown as not set up, in words.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any

import httpx

FLOW_COOKIE = "hive_connect_flow"
FLOW_MAX_AGE = 10 * 60
FLOW_PATH = "/connections"

GOOGLE = "google"
LINKEDIN = "linkedin"
PROVIDERS = (GOOGLE, LINKEDIN)

#: The tools' accounts each provider's consent opens.
ACCOUNTS = {GOOGLE: ("gmail", "calendar"), LINKEDIN: ("linkedin",)}
NAME = {GOOGLE: "Google", LINKEDIN: "LinkedIn"}
WHAT = {GOOGLE: "your mail and your calendar",
        LINKEDIN: "your LinkedIn posts"}

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_SCOPES = ["https://www.googleapis.com/auth/gmail.modify",
                 "https://www.googleapis.com/auth/calendar",
                 "openid", "email"]

LINKEDIN_AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
LINKEDIN_USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
LINKEDIN_SCOPES = "openid profile email w_member_social"


class ConnectFailed(Exception):
    """The connection could not be made; the message is for the person."""


@dataclass(frozen=True)
class Provider:
    key: str
    client_id: str
    client_secret: str
    redirect_url: str


def provider(key: str) -> Provider | None:
    """The provider's application as the operator configured it, or None."""
    prefix = f"HIVE_{key.upper()}_"
    values = [os.getenv(prefix + name, "").strip()
              for name in ("CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URL")]
    if not all(values):
        return None
    return Provider(key, *values)


def not_set_up(key: str) -> str:
    return (f"{NAME[key]} sign-in is not set up on this hive yet, so nobody "
            "can connect it. The person who runs the hive registers the "
            f"application with {NAME[key]} and gives its details to the site; "
            "ask them.")


def begin(config: Provider) -> tuple[str, dict[str, str]]:
    """(the provider's address to send the browser to, the flow to remember).

    The caller adds who is connecting before the flow is signed."""
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = hashlib.sha256(verifier.encode("ascii")).digest()
    import base64
    code_challenge = base64.urlsafe_b64encode(challenge).rstrip(b"=").decode()
    flow = {"state": state, "verifier": verifier, "provider": config.key}
    if config.key == GOOGLE:
        query = {
            "client_id": config.client_id, "redirect_uri": config.redirect_url,
            "response_type": "code", "scope": " ".join(GOOGLE_SCOPES),
            # Offline and consent each time: without both Google gives no
            # renewal token on a second connection, and the tools could not
            # keep the connection alive.
            "access_type": "offline", "prompt": "consent",
            "include_granted_scopes": "false", "state": state,
            "code_challenge": code_challenge, "code_challenge_method": "S256",
        }
        return f"{GOOGLE_AUTH_URL}?{urllib.parse.urlencode(query)}", flow
    query = {
        "response_type": "code", "client_id": config.client_id,
        "redirect_uri": config.redirect_url, "scope": LINKEDIN_SCOPES,
        "state": state,
    }
    return f"{LINKEDIN_AUTH_URL}?{urllib.parse.urlencode(query)}", flow


async def _post(url: str, data: dict[str, str], who: str) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.post(url, data=data, headers={
                "Content-Type": "application/x-www-form-urlencoded"})
    except httpx.HTTPError as exc:
        raise ConnectFailed(
            f"{who} could not be reached ({type(exc).__name__}), so nothing "
            "was connected. Try again in a moment.") from exc
    if response.status_code != 200:
        raise ConnectFailed(
            f"{who} would not accept the sign-in ({response.status_code}), so "
            "nothing was connected. Start again from Connect.")
    try:
        body = response.json()
    except ValueError as exc:
        raise ConnectFailed(
            f"{who} answered something unreadable, so nothing was "
            "connected.") from exc
    if not isinstance(body, dict) or not body.get("access_token"):
        raise ConnectFailed(f"{who} gave no access, so nothing was connected.")
    return body


async def _get(url: str, token: str) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {token}"})
        body = response.json() if response.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        body = {}
    return body if isinstance(body, dict) else {}


async def finish(config: Provider, code: str, verifier: str
                 ) -> tuple[str, str | None]:
    """Exchange the consent for a sign-in. Returns (the sign-in as the text
    the tools read, the account's name for the page). Raises `ConnectFailed`
    with words for the person."""
    who = NAME[config.key]
    now = int(time.time())
    if config.key == GOOGLE:
        body = await _post(GOOGLE_TOKEN_URL, {
            "grant_type": "authorization_code", "code": code,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "redirect_uri": config.redirect_url, "code_verifier": verifier,
        }, who)
        if not body.get("refresh_token"):
            raise ConnectFailed(
                "Google gave no way to keep the connection alive, so nothing "
                "was connected. Remove this app in your Google account's "
                "security settings and connect again.")
        granted = str(body.get("scope") or "").split()
        missing = [n for n, scope in (("Gmail", GOOGLE_SCOPES[0]),
                                      ("Calendar", GOOGLE_SCOPES[1]))
                   if scope not in granted]
        if missing:
            raise ConnectFailed(
                f"Google was not given access to {' and '.join(missing)}, so "
                "nothing was connected. Connect again and leave every box "
                "ticked.")
        info = await _get(GOOGLE_USERINFO_URL, body["access_token"])
        expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(
            now + int(body.get("expires_in", 3600))))
        token = {
            "token": body["access_token"],
            "refresh_token": body["refresh_token"],
            "token_uri": GOOGLE_TOKEN_URL,
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "scopes": str(body.get("scope") or " ".join(GOOGLE_SCOPES)).split(),
            "expiry": expiry,
        }
        return json.dumps(token), (str(info.get("email") or "") or None)
    body = await _post(LINKEDIN_TOKEN_URL, {
        "grant_type": "authorization_code", "code": code,
        "client_id": config.client_id, "client_secret": config.client_secret,
        "redirect_uri": config.redirect_url,
    }, who)
    info = await _get(LINKEDIN_USERINFO_URL, body["access_token"])
    if not info.get("sub"):
        raise ConnectFailed(
            "LinkedIn did not say whose account this is, so nothing was "
            "connected. Try again.")
    token = {
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token"),
        "expires_at": now + int(body.get("expires_in", 5184000)),
        "refresh_token_expires_at": now + int(
            body.get("refresh_token_expires_in", 31536000)),
        "user_id": info.get("sub"), "name": info.get("name"),
        "client_id": config.client_id, "client_secret": config.client_secret,
    }
    return json.dumps(token), (str(info.get("name") or "") or None)


def summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the page shows for each provider, from a person's connection rows
    (which carry no sign-in). Plain words; one entry for each provider."""
    by_service = {row["service"]: row for row in rows}
    out = []
    for key in PROVIDERS:
        mine = [by_service[s] for s in ACCOUNTS[key] if s in by_service]
        configured = provider(key) is not None
        entry: dict[str, Any] = {
            "key": key, "name": NAME[key], "what": WHAT[key],
            "configured": configured, "state": "none", "words": "",
            "account": "", "setup": "" if configured else not_set_up(key)}
        if mine:
            broken = next((r for r in mine if r["broken_at"] is not None), None)
            entry["account"] = str(mine[0]["account"] or "")
            if broken is not None:
                entry["state"] = "stopped"
                entry["words"] = (
                    f"Stopped working: {broken['broken_reason']}. Your minds "
                    f"are told so. Connect {NAME[key]} again to fix it.")
            elif len(mine) < len(ACCOUNTS[key]):
                entry["state"] = "stopped"
                entry["words"] = (
                    f"Only part of {NAME[key]} is connected, so some of your "
                    f"minds' calls are refused. Connect {NAME[key]} again.")
            else:
                entry["state"] = "connected"
                entry["words"] = f"Connected. Your minds use this account for {WHAT[key]}."
        else:
            entry["words"] = (f"Not connected. Your minds are told so when "
                              f"they ask for {WHAT[key]}.")
        out.append(entry)
    return out
