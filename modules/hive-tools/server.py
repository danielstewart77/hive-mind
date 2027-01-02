"""HiveTools FastAPI application — main entry point."""

from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

import auth_api
from auth_api import (
    bearer_value,
    may_decide,
    require_api_token_or_person,
    require_person,
)
from hive_data import access
import store
from hitl import (
    HITLRefused,
    UncapturableCall,
    UnknownAction,
    close_waiting_requests,
    effective_status,
    review_of,
    respond_to_hitl,
    seed_default_hitl_settings,
    sync_tool_registry,
)
from hive_logging import configure_logging, install_fastapi_logging, log_event
from schemas import HITLRespondRequest
from tools.docker_ops import BlockedProjectError, ContainerRefused

log = configure_logging("hive-tools")

async def _record_is_the_callers_to_read(
    request: Request, caller: str, row: dict
) -> bool:
    """Whether this caller may read a HITL request's record: the mind that
    asked it, on its own record, or a person who may decide it. Judged on
    the presented key's own role, so a person is never read as the mind a
    username happens to match (review 887, minor)."""
    header = request.headers.get("Authorization", "")
    key = (await access.key_for(bearer_value(header))
           if header.startswith("Bearer ") else None)
    if key is not None and key.role == access.MIND:
        return (str(key.holder).strip().lower()
                == str(row.get("caller_mind") or "").strip().lower())
    return await may_decide(caller, str(row.get("caller_mind") or ""))


def create_app() -> FastAPI:
    """Application factory."""
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        """Open the store, seed what a fresh install needs, then run.

        The store is opened here rather than while the app is being built,
        because opening a connection pool is async and because a module that
        connected at import would do it again in every test that imported
        it. Everything that writes at startup therefore also happens here:
        the bootstrap admin, the shipped approval modes, and the gated tools
        the routers registered as they were imported.

        Then: pick up a training run this process was watching when it died.
        The watcher holding the restore obligation lives in this process's
        event loop, so a redeploy mid-run would otherwise leave the voice
        stack stopped and Ollama evicted with nobody left to put them
        back. The journal on disk is what survives; this reads it.
        """
        # First, and raising: with no database named this refuses before
        # anything below can read an empty store and seed it.
        await store.open()
        log.info("hive-tools store: postgres")
        if not os.environ.get("HIVE_SITE_PUBLIC_URL", "").strip():
            log.warning(
                "HIVE_SITE_PUBLIC_URL is not set: an approval notice will carry "
                "only the path /approvals/<id>, not a link a person can open. "
                "Set it to the hive site's address as a browser reaches it.")

        # A request still waiting belongs to a call the last process held and
        # lost with it; nothing is left to release, so none stays decidable.
        closed = await close_waiting_requests()
        if closed:
            log.info("closed %d request(s) whose held call died with the "
                     "last process", closed)

        await seed_default_hitl_settings()

        # Every tool router has been imported by now, so `hitl_gate()`'s
        # side effects have populated `hitl._REGISTERED_TOOLS`. Seeding is
        # insert-if-absent: a mode the operator turned off stays off across
        # a restart.
        await sync_tool_registry()

        try:
            from tools import training_gpu

            from tools.training import close_ledger_run

            outcome = await training_gpu.reconcile(
                notify=training_gpu.notify_owner, close_run=close_ledger_run
            )
            if outcome.get("action") != "nothing-to-do":
                log.info("training.gpu.reconcile outcome=%s", outcome)
        except Exception as exc:  # noqa: BLE001 - startup must not be fatal
            log.warning("training.gpu.reconcile_failed error=%s", exc)
        try:
            yield
        finally:
            await store.close()

    app = FastAPI(
        title="HiveTools",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    install_fastapi_logging(app, log, "hive-tools")

    # ---- Health ----
    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # ---- Approving: a person's own key, on the hive site's behalf ----
    # `waiting` is registered before `/hitl/{request_id}` so it is not read
    # as a request's identifier.
    @app.get("/hitl/waiting")
    async def hitl_waiting(person: str = Depends(require_person)) -> Any:
        """Requests waiting on this person: those of their own minds, or all
        of them for an administrator. Without the content of the calls."""
        now = int(time.time())
        rows = []
        for row in await store.waiting_requests(now):
            if await may_decide(person, str(row["caller_mind"])):
                rows.append({
                    "hitl_request_id": row["id"],
                    "caller_mind": row["caller_mind"],
                    "tool_name": row["tool_name"],
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                })
        return {"waiting": rows}

    @app.get("/hitl/{request_id}/review")
    async def hitl_review(request_id: str,
                          person: str = Depends(require_person)) -> Any:
        """One request, in full, for a person who may decide it; anyone else
        is refused and told nothing of it."""
        review = await review_of(request_id, int(time.time()))
        if review is None:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        if not await may_decide(person, str(review["caller_mind"])):
            return JSONResponse(
                {"detail": "You may not decide this request: only the owner "
                           "of the mind that asked, or an administrator, may."},
                status_code=403)
        return review

    # ---- What a request is: the record of who asked, for what, and how it ended
    @app.get("/hitl/{request_id}")
    async def hitl_status(
        request_id: str,
        request: Request,
        caller: str = Depends(require_api_token_or_person),
    ) -> Any:
        """A request's record: who asked, for what, when, and who decided it.
        The call itself is answered on the connection that made it; this is
        only the record. The content of the call is not in it.

        The record belongs to the mind that asked and to the persons who may
        decide it; every other key is told nothing of it, in the words an
        absent row gets, so ids cannot be walked for what other minds are
        asking (review 887, minor)."""
        row = await store.request(request_id)
        if row is None:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        if not await _record_is_the_callers_to_read(request, caller, row):
            return JSONResponse({"detail": "Not found"}, status_code=404)
        status = effective_status(row, int(time.time()))
        answer = {
            "hitl_request_id": row["id"],
            "status": status,
            "tool_name": row["tool_name"],
            "caller_mind": row["caller_mind"],
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
            "decided_by": row.get("decided_by"),
        }
        code = {"pending": 202, "denied": 403, "expired": 408}.get(status, 200)
        return JSONResponse(answer, status_code=code)

    @app.post("/hitl/{request_id}/respond")
    async def hitl_respond(
        request_id: str,
        body: HITLRespondRequest,
        # A person's own key only: a mind's key is refused before anything is
        # decided, so a mind cannot approve the call it asked for.
        caller: str = Depends(require_person),
    ) -> Any:
        asked = await store.request(request_id)
        if asked is not None and not await may_decide(
                caller, str(asked["caller_mind"])):
            return JSONResponse(
                {"detail": "You may not decide this request: only the owner "
                           "of the mind that asked, or an administrator, may."},
                status_code=403)
        try:
            result = await respond_to_hitl(request_id, body.action, caller)
        except UnknownAction as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if result is None:
            return JSONResponse({"detail": "Not found"}, status_code=404)
        if "error" in result and result["error"] == "already_resolved":
            return JSONResponse(result, status_code=409)
        log_event(
            log, "hitl.responded", request_id=request_id, action=body.action,
            caller=caller, status=result["status"],
        )
        return JSONResponse(result, status_code=200)

    # Exception handlers
    @app.exception_handler(HITLRefused)
    async def hitl_refused_handler(request: Request, exc: HITLRefused) -> JSONResponse:
        """The held call's answer when no person said yes: the same call that
        waited is told no, plainly. 403 for a denial, 408 for no answer in
        time."""
        return JSONResponse(
            {"hitl_request_id": exc.request_id, "status": exc.status,
             "decided_by": exc.decided_by, "approved": False,
             "error": exc.message},
            status_code=403 if exc.status == "denied" else 408)

    @app.exception_handler(UncapturableCall)
    async def uncapturable_call_handler(
        request: Request, exc: UncapturableCall,
    ) -> JSONResponse:
        """A gated call whose body cannot be stored as the call it was.

        400 and not 500: the fault is in what arrived, and the sentence says
        what about it. Before this it was an unhandled `ValueRefused` from
        the database driver - an opaque 500, with no approval queued and no
        notification sent, so the gated call simply failed.
        """
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(BlockedProjectError)
    async def blocked_project_handler(
        request: Request, exc: BlockedProjectError,
    ) -> JSONResponse:
        """A mutating operation on a project that may not be mutated.

        403, because the caller authenticated fine and is not allowed to do
        this - and not 500, which is what it answered while the handler's
        own import sat inside `except ImportError: pass` against a class
        that did not exist. Not 200 either, which is what that handler said:
        a refusal reported as a success is a caller that believes its
        `compose up` ran.

        Registered directly rather than behind a swallowed import. The
        router includes below are optional and belong in a `try`; an
        exception class this application's own code raises is not.
        """
        return JSONResponse({"error": str(exc)}, status_code=403)

    @app.exception_handler(ContainerRefused)
    async def container_refused_handler(
        request: Request, exc: ContainerRefused,
    ) -> JSONResponse:
        """A container the caller may not touch (feature 834, story 1183).

        403 when the container is not the caller's to act on — a mind that is
        not theirs, a container that is not a mind, a whole project — and 503
        when the hive's record could not be read to find out. The words ride
        in `error`, the shape the hive site carries to the person at 403."""
        return JSONResponse({"error": str(exc)},
                            status_code=exc.status_code)

    # Include tool routers
    try:
        from tools.calendar import router as calendar_router

        app.include_router(calendar_router)
    except ImportError:
        pass

    try:
        from tools.gmail import router as gmail_router

        app.include_router(gmail_router)
    except ImportError:
        pass

    try:
        from tools.linkedin import router as linkedin_router

        app.include_router(linkedin_router)
    except ImportError:
        pass

    try:
        from tools.docker_ops import router as docker_router

        app.include_router(docker_router)
    except ImportError:
        pass

    # The rename routes are never dropped quietly. An image built without what the rename needs
    # (zstandard, which reads dsh's conversation logs) used to answer "not found" to every rename
    # with nothing said anywhere. It now logs the cause and answers every rename route with that
    # cause in plain words, so the page tells the person and the operator rebuilds the image.
    try:
        from tools.mind_rename import router as rename_router
        app.include_router(rename_router)
    except ImportError as exc:
        cause = ("mind rename is not available in this tools image. "
                 "Rebuild the tools image (docker compose build hive-tools), "
                 "do not just restart it")
        # The exception's own text — which module is missing — goes to the
        # log, not into a body this unauthenticated route answers to any
        # caller (review 887, nit).
        log.error("hive-tools rename routes missing: %s", exc)

        @app.api_route("/docker/mind-renames/{rest:path}", methods=["GET", "POST"])
        async def rename_unavailable(rest: str) -> JSONResponse:
            return JSONResponse({"error": cause}, status_code=503)

    try:
        from tools.browser import router as browser_router

        app.include_router(browser_router)
    except ImportError:
        pass

    try:
        from tools.ollama import router as ollama_router

        app.include_router(ollama_router)
    except ImportError:
        pass

    try:
        from tools.sms import router as sms_router

        app.include_router(sms_router)
    except ImportError:
        pass

    try:
        from tools.training import router as training_router

        app.include_router(training_router)
    except ImportError:
        pass

    try:
        from tools.schema import router as schema_router

        app.include_router(schema_router)
    except ImportError:
        pass

    return app


# Module-level app for `python server.py` and uvicorn
app = create_app()


if __name__ == "__main__":
    import uvicorn

    log.info("Starting HiveTools on 0.0.0.0:9421")
    uvicorn.run(app, host="0.0.0.0", port=9421, log_config=None, access_log=False)
