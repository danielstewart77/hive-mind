"""Docker Ops FastAPI router."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from auth_api import bearer_value, require_api_token, require_api_token_or_person
from hive_data import access
from hitl import _check_hitl, hitl_gate
import store

log = logging.getLogger(__name__)

router = APIRouter(prefix="/docker", tags=["docker"])

# Basenames whose mutating operations are permanently blocked.
MUTATE_BLOCKED = {"hive_mind_mcp", "hive-tools"}

# --- Who may restart, rebuild or change a container (feature 834, story 1183,
# --- requirements 76 to 78; behaviour B35). A person who is not an
# --- administrator may act only on the container of a mind they own, read
# --- from the hive's record of owners at the moment of the request, never
# --- from what the request says about itself; the plain restart of their own
# --- mind needs nobody's approval (Daniel, 2 January 2027: "Yes"). Every
# --- refusal says why, in plain words (Daniel's standing rule of 29 November
# --- 2026: errors are never silent).

NO_MIND_NAMED = (
    "This call names no mind, so it is not yours to restart: a person who is "
    "not an administrator may act only on the container of a mind they own, "
    "and a whole project — every container at once — is an administrator's. "
    "The call did not run."
)

NOT_A_MIND = (
    "{service} is not a mind of the hive, so it is not yours to restart. A "
    "person who is not an administrator may restart, rebuild or change only "
    "the container of a mind they own; a container that is not a mind — a "
    "part of the hive itself — is an administrator's. The call did not run."
)

MIND_NO_OWNER = (
    "{service} has no owner recorded, so it is nobody's to restart but an "
    "administrator's. The call did not run."
)

MIND_SOMEONE_ELSE = (
    "{service} belongs to {owner}, not to you, so it is not yours to restart. "
    "A person who is not an administrator may restart, rebuild or change only "
    "the container of a mind they own. The call did not run."
)


async def _caller_kind(request: Request, caller: str) -> tuple[str, str]:
    """Whether the presented key is a person's own or a mind's, as `("person",
    username)` or `("mind", holder)`. Read from the one record of keys on this
    call, the same record the caller dependency took the key from: the gate
    needs to tell a person from a mind, and the record is what says which."""
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        key = await access.key_for(bearer_value(header))
        if key is not None and key.role == access.USER_KEY:
            return "person", key.username
    return "mind", caller


async def _own_mind_refusal(person: str, service: str) -> str | None:
    """Why a person who is not an administrator may not act on the container
    this call names, or None when the container is a mind they own. Whose mind
    it is comes from the hive's record of owners, read now. Raises 503 when
    the record cannot be read: fail closed, said why."""
    if not service.strip():
        return NO_MIND_NAMED
    try:
        owner = await store.mind_owner(service)
    except Exception as exc:  # noqa: BLE001 - fail closed, said why
        raise ContainerRefused(
            f"hive-tools could not read whose mind {service} is, so the "
            "request is refused. Nothing ran.",
            status_code=503,
        ) from exc
    if owner is None:
        return NOT_A_MIND.format(service=service)
    if not owner:
        return MIND_NO_OWNER.format(service=service)
    if owner != person.strip().lower():
        return MIND_SOMEONE_ELSE.format(service=service, owner=owner)
    return None


#: The containers a mutating call is carrying right now, by project path and
#: service: a second ask for the same container while one is under way is
#: answered plainly, not run twice (story 1183's done-means).
_IN_FLIGHT: set[tuple[str, str]] = set()

#: What each mutating route calls its action, for the plain answer.
_ACTION_WORD = {
    "docker_compose_up": "rebuild",
    "docker_compose_restart": "restart",
    "docker_compose_down": "take down",
}


def _in_flight_key(path: str, service: str) -> tuple[str, str]:
    return (os.path.normpath(os.path.abspath(path)), service.strip().lower())


def _already_under_way(tool_name: str, service: str) -> JSONResponse:
    """The plain answer to a second ask while one is under way. 403 and not
    409 because the hive site carries the tools' own words to the person only
    at 403 and 408; widening that is an edit to the site's main.py, which
    story 1183 defers to story 1173 (same file)."""
    target = service or "the whole project"
    return JSONResponse(
        {"error": (f"A {_ACTION_WORD.get(tool_name, 'change')} of {target} is "
                   "already under way; this second one was not run. Ask again "
                   "once it has finished.")},
        status_code=403,
    )


class BlockedProjectError(Exception):
    """Raised for a mutating operation on a project that may not be mutated.

    A class, because `server.py` has had a handler for this name since
    before the name existed: the import was wrapped in `except ImportError:
    pass`, so the handler was silently never registered and the one refusal
    it was written to shape has been answering `500 Internal Server Error`
    ever since. `docker compose up` on hive-tools' own directory is the
    service restarting itself mid-request, which is a refusal and not a
    fault.
    """


class ContainerRefused(Exception):
    """A container the caller may not touch (feature 834, story 1183).

    `status_code` is 403 when the container is not the caller's to act on,
    and 503 when the hive's record could not be read to find out. The words
    ride in `error`, the shape the hive site carries to the person; the gate
    raises this rather than answering it, because a dependency's return value
    is the route's argument, not a short-circuit.
    """

    def __init__(self, message: str, status_code: int = 403) -> None:
        super().__init__(message)
        self.status_code = status_code


def _run_subprocess(
    cmd: list[str], cwd: str, env: dict[str, str] | None = None, timeout: int = 120
) -> tuple[int, str, str]:
    """Run a subprocess and return (returncode, stdout, stderr)."""
    run_env = {**os.environ, **(env or {})}
    try:
        result = subprocess.run(
            cmd, cwd=cwd, env=run_env, capture_output=True, text=True, timeout=timeout
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"Command timed out after {timeout}s"
    except FileNotFoundError:
        return -1, "", f"Command not found: {cmd[0]}"


_SERVICE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_service(service: str) -> str | None:
    """A compose service name is a plain name: one that starts with a dash
    would be read by `docker compose` as an option of its own."""
    if service and not _SERVICE_NAME.match(service):
        return f"Not a service name: {service!r}"
    return None


def _validate_path(path: str) -> str | None:
    """Return error message if path is unusable, None if OK."""
    if not path:
        return "path is required"
    if not os.path.isdir(path):
        return f"Path not found: {path}"
    return None


def _compose_cmd(path: str, subcmd: list[str]) -> tuple[list[str], str]:
    """Build a docker compose command for the given path."""
    compose_file = os.path.join(path, "docker-compose.yml")
    cmd = ["docker", "compose", "-f", compose_file] + subcmd
    return cmd, path


def _result_json(rc: int, stdout: str, stderr: str) -> dict[str, Any]:
    return {
        "status": "success" if rc == 0 else "error",
        "return_code": rc,
        "stdout": stdout[-3000:] if len(stdout) > 3000 else stdout,
        "stderr": stderr[-3000:] if len(stderr) > 3000 else stderr,
    }


def docker_mutate_gate(tool_name: str, *, mind_target: bool = False):
    """Dependency for mutating docker endpoints.

    A mind's key, or a person's own key: the hive site restarts a mind for a
    signed-in person with that person's key, and the request waits on an
    approval as theirs.

    `mind_target` marks the routes that restart, rebuild or otherwise change
    the container a compose service names (story 834, 1183): for those, a
    person who is not an administrator is refused for anything that is not a
    mind they own — read from the hive's record at the moment of the request —
    and the plain restart of their own mind runs without waiting for anyone's
    approval. The refusal comes before any approval is raised, so a stranger's
    ask is answered, not held.
    """

    # Register for default approval seeding just like other gated tools.
    # Keep the Docker dependency below: it records the query string that
    # selects the project, so the person sees which project they approve.
    hitl_gate(tool_name)

    async def _check(
        request: Request,
        path: str = Query(...),
        service: str = Query(""),
        caller_mind: str = Depends(require_api_token_or_person),
    ) -> str:
        if os.path.basename(os.path.normpath(path)) in MUTATE_BLOCKED:
            raise BlockedProjectError(
                f"Mutating operations on '{path}' are blocked. This project "
                "runs the service handling the request, so composing it "
                "down or up from here would end the request that asked.")
        if mind_target:
            kind, _ = await _caller_kind(request, caller_mind)
            if kind == "person":
                try:
                    admins = await store.admin_usernames()
                except Exception as exc:  # noqa: BLE001 - fail closed, said why
                    raise ContainerRefused(
                        "hive-tools could not read who the hive's "
                        "administrators are, so the request is refused. "
                        "Nothing ran.",
                        status_code=503,
                    ) from exc
                if caller_mind not in admins:
                    refusal = await _own_mind_refusal(caller_mind, service)
                    if refusal:
                        raise ContainerRefused(refusal)
                    if tool_name == "docker_compose_restart":
                        # The plain restart of one's own mind: it happens
                        # without waiting for anyone's approval (requirement
                        # 76). A rebuild keeps the approval it needs today.
                        return caller_mind
        body_bytes = await request.body()
        qs = str(request.query_params)
        tool_path = f"{request.url.path}?{qs}" if qs else request.url.path
        return await _check_hitl(
            tool_name,
            caller_mind,
            tool_method=request.method,
            tool_path=tool_path,
            tool_body=body_bytes.decode("utf-8", errors="replace"),
            gone=request.is_disconnected,
        )

    return _check


# ---- Mutating endpoints (default HITL: on) ----


@router.post("/up")
async def compose_up(
    path: str = Query(...),
    service: str = "",
    caller: str = Depends(docker_mutate_gate("docker_compose_up", mind_target=True)),
) -> Any:
    """Build and start a Docker Compose project."""
    err = _validate_path(path) or _validate_service(service)
    if err:
        return {"error": err}
    key = _in_flight_key(path, service)
    if key in _IN_FLIGHT:
        return _already_under_way("docker_compose_up", service)
    _IN_FLIGHT.add(key)
    try:
        subcmd = ["up", "-d", "--build"] + ([service] if service else [])
        cmd, cwd = _compose_cmd(path, subcmd)
        rc, stdout, stderr = await asyncio.to_thread(
            _run_subprocess, cmd, cwd, timeout=300)
    finally:
        _IN_FLIGHT.discard(key)
    return _result_json(rc, stdout, stderr)


@router.post("/restart")
async def compose_restart(
    path: str = Query(...),
    service: str = "",
    caller: str = Depends(docker_mutate_gate(
        "docker_compose_restart", mind_target=True)),
) -> Any:
    """Restart a Docker Compose service or whole project."""
    err = _validate_path(path) or _validate_service(service)
    if err:
        return {"error": err}
    key = _in_flight_key(path, service)
    if key in _IN_FLIGHT:
        return _already_under_way("docker_compose_restart", service)
    _IN_FLIGHT.add(key)
    try:
        subcmd = ["restart"] + ([service] if service else [])
        cmd, cwd = _compose_cmd(path, subcmd)
        rc, stdout, stderr = await asyncio.to_thread(
            _run_subprocess, cmd, cwd)
    finally:
        _IN_FLIGHT.discard(key)
    return _result_json(rc, stdout, stderr)


@router.post("/down")
async def compose_down(
    path: str = Query(...),
    caller: str = Depends(docker_mutate_gate(
        "docker_compose_down", mind_target=True)),
) -> Any:
    """Stop and remove all containers in a project."""
    err = _validate_path(path)
    if err:
        return {"error": err}
    key = _in_flight_key(path, "")
    if key in _IN_FLIGHT:
        return _already_under_way("docker_compose_down", "")
    _IN_FLIGHT.add(key)
    try:
        cmd, cwd = _compose_cmd(path, ["down"])
        rc, stdout, stderr = await asyncio.to_thread(
            _run_subprocess, cmd, cwd)
    finally:
        _IN_FLIGHT.discard(key)
    return _result_json(rc, stdout, stderr)


# ---- Read-only endpoints (default HITL: off) ----


@router.get("/logs")
async def compose_logs(
    path: str = Query(...),
    service: str = "",
    tail: int = 50,
    caller: str = Depends(hitl_gate("docker_compose_logs")),
) -> Any:
    """Fetch recent logs from a Docker Compose project."""
    err = _validate_path(path) or _validate_service(service)
    if err:
        return {"error": err}
    tail = max(1, min(tail, 500))
    subcmd = ["logs", "--tail", str(tail), "--no-color"] + ([service] if service else [])
    cmd, cwd = _compose_cmd(path, subcmd)
    rc, stdout, stderr = _run_subprocess(cmd, cwd=cwd, timeout=15)
    output = stdout + stderr
    return {
        "status": "success" if rc == 0 else "error",
        "path": path,
        "service": service or "(all)",
        "lines": tail,
        "logs": output[-5000:] if len(output) > 5000 else output,
    }


@router.get("/status")
async def compose_status(
    path: str = Query(...),
    caller: str = Depends(hitl_gate("docker_compose_status")),
) -> Any:
    """Show running containers in a project."""
    err = _validate_path(path)
    if err:
        return {"error": err}
    cmd, cwd = _compose_cmd(path, ["ps", "--format", "json"])
    rc, stdout, stderr = _run_subprocess(cmd, cwd=cwd, timeout=10)

    if rc != 0:
        return {"error": stderr or "Failed to get status"}

    services: list[dict[str, str]] = []
    for line in stdout.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            svc = json.loads(line)
            services.append({
                "service": svc.get("Service", ""),
                "name": svc.get("Name", ""),
                "state": svc.get("State", ""),
                "status": svc.get("Status", ""),
                "health": svc.get("Health", ""),
            })
        except json.JSONDecodeError:
            continue

    return {"path": path, "services": services}


@router.get("/containers")
async def list_containers(
    show_all: bool = False,
    caller: str = Depends(hitl_gate("docker_list_containers")),
) -> Any:
    """List Docker containers on the host."""
    cmd = ["docker", "ps", "--format", "json"] + (["--all"] if show_all else [])
    rc, stdout, stderr = _run_subprocess(cmd, cwd="/tmp", timeout=10)
    if rc != 0:
        return {"error": stderr or "Failed to list containers"}

    containers: list[dict[str, str]] = []
    for line in stdout.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            c = json.loads(line)
            containers.append({
                "name": c.get("Names", ""),
                "image": c.get("Image", ""),
                "state": c.get("State", ""),
                "status": c.get("Status", ""),
                "ports": c.get("Ports", ""),
            })
        except json.JSONDecodeError:
            continue

    return {"containers": containers, "count": len(containers)}


@router.get("/networks")
async def list_networks(
    caller: str = Depends(hitl_gate("docker_list_networks")),
) -> Any:
    """List all Docker networks."""
    rc, stdout, stderr = _run_subprocess(
        ["docker", "network", "ls", "--format", "json"], cwd="/tmp", timeout=10
    )
    if rc != 0:
        return {"error": stderr or "Failed to list networks"}

    networks: list[dict[str, str]] = []
    for line in stdout.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            n = json.loads(line)
            networks.append({
                "name": n.get("Name", ""),
                "driver": n.get("Driver", ""),
                "scope": n.get("Scope", ""),
            })
        except json.JSONDecodeError:
            continue

    return {"networks": networks, "count": len(networks)}
