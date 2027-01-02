"""The recorded inference proxies, written where each Mind's program reads them.

Story 1172, requirement 3: the trusted list comes from the hive, from outside
the Mind's folder. The console writes it beside the Mind's key files — the one
folder mounted read-only into the Mind and writable by the console alone
(mind_key_files.py) — whenever the recorded list changes: a connection saved
or deleted, a Mind bound or moved onto a connection, a Mind created, and at
the console's start. The Mind's program (core/mind_key.py, kept equal by hand
across the two images as the key shape is) reads it and refuses to hand the
Mind's key to any address it does not name, saying why in plain words; a list
that cannot be read refuses too, never guessing.

The write is never silent (feature 1093): a Mind whose list could not be
written is returned with the plain words of why, and the routes that change
the list or the binding say them on their answer.
"""
from __future__ import annotations

import logging

import mind_key_files
import provider_data

log = logging.getLogger("hive-control-plane")


async def write_for(name: str) -> str:
    """Write the recorded proxies for one Mind. "" when written; otherwise the
    plain words of why it could not be."""
    try:
        addresses = await provider_data.recorded_proxy_addresses()
    except Exception as exc:  # noqa: BLE001 - said in the record, never fatal
        return f"The recorded inference proxies could not be read ({exc})."
    try:
        mind_key_files.write_inference_list(name, addresses)
    except mind_key_files.KeyFileError as exc:
        return (f"The recorded inference proxies could not be written beside "
                f"{name}'s key ({exc}). Until the list is there, the Mind's "
                "inference is refused, and it says so.")
    return ""


async def write_all() -> list[tuple[str, str]]:
    """Every Mind that has a key folder: (name, plain words of why its list
    could not be written, or ""). Called at the console's start and after any
    change to the recorded list, so a running Mind reads the list the hive
    holds on its next check."""
    out: list[tuple[str, str]] = []
    for name in mind_key_files.names():
        problem = await write_for(name)
        if problem:
            out.append((name, problem))
    return out
