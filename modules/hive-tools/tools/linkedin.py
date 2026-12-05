"""LinkedIn FastAPI router -- migrated from hive_mind_mcp."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request

import connections
from auth_api import require_own_accounts_token, the_account
from hitl import _check_hitl
from schemas import LinkedInPostRequest

log = logging.getLogger(__name__)

router = APIRouter(prefix="/linkedin", tags=["linkedin"])

_UGC_POSTS_URL = "https://api.linkedin.com/v2/ugcPosts"
_ASSETS_URL = "https://api.linkedin.com/v2/assets?action=registerUpload"


def _post_to_linkedin_impl(token: dict[str, Any], content: str,
                           image_path: str = "") -> dict[str, Any]:
    """Post as the person whose connection `token` is.

    The sign-in was renewed by the gate before this runs, under the lock that
    lets one of a person's minds renew at a time, so nothing here renews or
    writes one back.
    """
    user_id = token.get("user_id")
    if not user_id:
        return {"error": "LinkedIn user ID missing. Connect LinkedIn again on "
                         "the Connections page of the hive site."}

    auth_headers = {
        "Authorization": f"Bearer {token['access_token']}",
        "Content-Type": "application/json",
        "X-Restli-Protocol-Version": "2.0.0",
    }

    try:
        import httpx

        share_content: dict[str, Any] = {
            "shareCommentary": {"text": content},
            "shareMediaCategory": "NONE",
        }

        post_body = {
            "author": f"urn:li:person:{user_id}",
            "lifecycleState": "PUBLISHED",
            "specificContent": {"com.linkedin.ugc.ShareContent": share_content},
            "visibility": {"com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC"},
        }

        resp = httpx.post(_UGC_POSTS_URL, json=post_body, headers=auth_headers, timeout=30)
        if resp.status_code not in (200, 201):
            return {"error": f"LinkedIn post failed ({resp.status_code}): {resp.text}"}

        post_id = resp.headers.get("x-restli-id", "unknown")
        return {"ok": True, "post_id": post_id, "message": "Posted successfully."}
    except Exception as e:
        return {"error": f"LinkedIn post failed: {e}"}


@router.post("/post")
async def post_to_linkedin(
    body: LinkedInPostRequest,
    request: Request,
    caller_mind: str = Depends(require_own_accounts_token),
) -> Any:
    """Post to LinkedIn as the person who owns the mind.

    The owner's connection is settled first (a mind whose owner has connected
    nothing is refused in plain words) and only then is the owner asked to
    approve, so nobody is asked to approve a post that would fail at once.
    """
    raw = await request.body()
    await _check_hitl(
        "linkedin_post", caller_mind,
        tool_method=request.method, tool_path=str(request.url.path),
        tool_body=raw.decode("utf-8", errors="replace"),
        gone=request.is_disconnected, service="linkedin")
    token = connections.parse(the_account().token)
    return _post_to_linkedin_impl(token, body.content, body.image_path)
