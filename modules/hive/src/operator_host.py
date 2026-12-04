"""SSH credentials for explicitly granted host Operators.

The host's sshd reads only the public records in authorized/. Each Mind
mounts only its own private directory. An existing role or a restore of a
container does not by itself authorize a key.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

CONTAINER_DIR = "/run/hive-operator"
ROOT_ENV = "HIVE_OPERATOR_HOST_ROOT"
SOURCE_ENV = "HIVE_OPERATOR_HOST_SOURCE"


def _root() -> Path | None:
    value = os.environ.get(ROOT_ENV)
    return Path(value) if value else None


@asynccontextmanager
async def serialize_role_changes():
    """Keep a saved role and a public key in order across console workers.

    The lock lives on the shared credential store, so a late grant cannot
    write a key after a different worker already removed the role.
    """
    root = _root()
    if root is None:
        yield
        return
    import fcntl

    fd = os.open(root / "role-change.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await asyncio.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _id(mind_id: str) -> str:
    return str(uuid.UUID(str(mind_id)))


def _source() -> str:
    value = os.environ.get(SOURCE_ENV, "")
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", value) or ".." in Path(value).parts:
        raise ValueError("The console has no valid Operator host credential source")
    return value.rstrip("/")


def volume(mind_id: str) -> str:
    return f"{_source()}/private/{_id(mind_id)}:{CONTAINER_DIR}:ro"


def active_volume(mind_id: str) -> str | None:
    root = _root()
    if root is not None and (root / "authorized" / (_id(mind_id) + ".pub")).is_file():
        return volume(mind_id)
    return None


def configured() -> bool:
    return _root() is not None


def _owner() -> tuple[int, int]:
    try:
        return int(os.environ["HIVE_MIND_UID"]), int(os.environ["HIVE_MIND_GID"])
    except (ValueError, KeyError):
        raise ValueError("Set numeric HIVE_MIND_UID and HIVE_MIND_GID for Operator credentials") from None


def _write(path: Path, data: bytes, mode: int, owner=None) -> None:
    fd, filename = tempfile.mkstemp(prefix=".new-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as out:
            os.fchmod(out.fileno(), mode)
            if owner is not None:
                os.fchown(out.fileno(), *owner)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(filename, path)
    finally:
        Path(filename).unlink(missing_ok=True)


def prepare(mind_id: str) -> None:
    """Make the private bundle. This alone cannot be used to log in."""
    root = _root()
    if root is None:
        return
    ident = _id(mind_id)
    _source()
    owner = _owner()
    _network(root)
    pin = (root / "known_hosts").read_bytes()
    if not re.fullmatch(rb"hive-operator ssh-ed25519 [A-Za-z0-9+/=]+\n", pin):
        raise ValueError("The Operator SSH host key is not configured")
    target = root / "private" / ident
    target.mkdir(mode=0o700, exist_ok=True)
    if target.is_symlink():
        raise ValueError("The Operator credential directory cannot be a symlink")
    os.chown(target, *owner)
    os.chmod(target, 0o700)
    if not (root / "authorized" / (ident + ".pub")).exists():
        key = Ed25519PrivateKey.generate()
        _write(target / "identity", key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
            serialization.NoEncryption()), 0o600, owner)
    _write(target / "known_hosts", pin, 0o644, owner)


def _network(root: Path) -> str:
    network = ipaddress.IPv4Network((root / "source_network").read_text(encoding="ascii").strip())
    if network.prefixlen < 8 or not network.is_private:
        raise ValueError("The Operator SSH source must be a private Docker network")
    return str(network)


def activate(mind_id: str) -> None:
    """Allow sshd to accept this Mind's key after an administrator's grant."""
    root = _root()
    if root is None:
        return
    ident = _id(mind_id)
    key = serialization.load_ssh_private_key(
        (root / "private" / ident / "identity").read_bytes(), password=None)
    public = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    options = f'from="{_network(root)}",restrict,pty '.encode("ascii")
    _write(root / "authorized" / (ident + ".pub"),
           options + public + b" hive-mind:" + ident.encode() + b"\n", 0o644)


def revoke(mind_id: str) -> None:
    """Revoke new connections without relying on container recreation."""
    root = _root()
    if root is not None:
        (root / "authorized" / (_id(mind_id) + ".pub")).unlink(missing_ok=True)


def withdraw_unheld(keep) -> list[str]:
    """Remove every public record no current Operator owns; say which went.

    Taking the role away removes a record as it happens. Removing the Mind
    itself is done at the gateway, which cannot reach this store, so a record
    can outlive its Mind. sshd accepts whatever is in authorized/, so what is
    kept is named and everything else goes.
    """
    root = _root()
    if root is None:
        return []
    held = set()
    for mind_id in keep:
        try:
            held.add(_id(mind_id))
        except ValueError:
            # Not an id a record could have been written under.
            continue
    gone = []
    for record in sorted((root / "authorized").glob("*.pub")):
        if record.stem in held:
            continue
        record.unlink(missing_ok=True)
        gone.append(record.stem)
    return gone
