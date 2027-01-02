"""Read a mind's Hive credential and its optional separate inference key.

The Hive credential always identifies the mind to the gateway, memory store
and tools. Most minds also use it for inference. A mind created with an
inference key already in use stores it in a sibling inference-key file and
uses it only with its inference provider.

Where the key comes from, in order:

* a FILE: `MIND_KEY_FILE` names a file inside a folder that is bind-mounted
  read-only into this mind alone, one folder per mind, kept outside the
  checkout. The console replaces the file atomically (temp file, fsync,
  rename), so a reader sees the old key or the new one, never half of one.
  `refresh` reads it with a modification-time cache, per request and per
  spawn, so a replaced key takes effect on the next request with no restart
  and no recreate;
* otherwise `MIND_KEY` in the environment (the transition: a mind started
  before it had a key folder, or whose file is not there yet).

Rules for the file: a missing file at the first read falls back to
`MIND_KEY`. After a good key has been read, a file that is unreadable,
garbled (not the shape of a key) or empty is ignored: the last good key stays
in use and the fault is logged once, never the key. A file that is read again
and is good wins over the environment.

In a file shared by several minds (the console's own env files) the old
spelling was `MIND_KEY_<NAME>`, the name upper-cased with hyphens as
underscores; `shared_variable` still names it, for the legacy lines the
retirement step removes.

The readers inside a mind were written against the per-service names
(`COMMS_BEARER_TOKEN`, `LUCENT_BEARER_TOKEN`, `HIVE_TOOLS_TOKEN` and the
inference-key names the harness binaries read) and per-mind hooks still read
those names. `apply_environment` sets them from the Hive credential, using
the separate key for inference when present. If there is no Hive credential,
the older per-service values stand. That fallback is the transition; it goes when the old values do.

Standard library only, so a hook or a skill script may copy `resolve`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass

#: What a mind's compose file names, inside the container.
KEY = "MIND_KEY"
#: What the mind's compose file reads the key from, in a shared file.
SHARED_PREFIX = "MIND_KEY_"
#: Names the file the key is read from, inside the container.
KEY_FILE = "MIND_KEY_FILE"
INFERENCE_FILE_NAME = "inference-key"
#: A mind on a direct or custom provider names its endpoint here, and its
#: harness reads the key as this provider token.
PROVIDER_ENDPOINT = "HIVE_PROVIDER_URL"
PROVIDER_TOKEN = "HIVE_PROVIDER_TOKEN"

#: The shape of a key: what the console accepts when one is pasted. Anything
#: else in the file (a half-written value, a stray line, a prompt) is not used.
KEY_SHAPE = re.compile(r"[A-Za-z0-9._~+/=-]{8,4096}")

_log = logging.getLogger("hive-mind.mind_key")

#: The names readers inside a mind look for, by what they are for. The first
#: of each is the one a service-specific reader reads; the harness binaries
#: read the inference names and must keep finding them.
GATEWAY = ("COMMS_BEARER_TOKEN", "HIVEMIND_BROKER_TOKEN")
MEMORY = ("LUCENT_BEARER_TOKEN",)
TOOLS = ("HIVE_TOOLS_TOKEN",)
INFERENCE = ("MIND_PROXY_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "DSH_API_KEY")
GENERIC_NAMES = GATEWAY + MEMORY + TOOLS + INFERENCE

#: The file the console writes the recorded inference proxies beside this
#: mind's key (story 1172, requirement 3): the trusted list comes from the
#: hive, from outside the mind's folder — this folder is mounted read-only
#: into this mind alone and is writable by the console alone. The shape is
#: kept equal by hand across the two images, as KEY_SHAPE is, and a test holds
#: the two together: {"addresses": [root URL, ...]}.
RECORDED_INFERENCE_FILE = "recorded-inference.json"

#: Every name a mind's program reads an inference address from: the base
#: address names in its environment, the env: block of its runtime.yaml, its
#: container file's environment (which arrives as the environment), the
#: provider_connection snapshot of its runtime.yaml, and the codex CLI's own
#: config.toml (story 1172, requirement 3).
INFERENCE_ADDRESS_NAMES = ("HIVE_PROVIDER_URL", "INFERENCE_PROXY_URL",
                           "ANTHROPIC_BASE_URL", "OPENAI_BASE_URL",
                           "OLLAMA_BASE_URL", "DSH_PROXY_BASE_URL")


def _root_url(value: str) -> str:
    """An address as the recorded list names it: no trailing slash, no /v1."""
    text = str(value or "").strip().rstrip("/")
    return text[:-3] if text.endswith("/v1") else text


def recorded_inference(environ: Mapping[str, str] | None = None) -> tuple[list[str], str]:
    """The addresses an administrator recorded as inference proxies, as the
    console wrote them beside this mind's key, and the plain words of why they
    could not be read ("" when they could).

    The list comes from the hive, from outside the mind's folder: the folder
    the key is read from is mounted read-only into this mind alone, so the
    mind's folder cannot add to the list or point it elsewhere. A list that is
    not there, or is not the shape the console writes, is a list that could not
    be read — the caller refuses the key and says so, never guessing."""
    target = os.environ if environ is None else environ
    key_file = str(target.get(KEY_FILE) or "").strip()
    if not key_file:
        return [], (f"this mind has no key folder to read the recorded proxies from "
                    f"({KEY_FILE} is not set)")
    path = os.path.join(os.path.dirname(key_file), RECORDED_INFERENCE_FILE)
    try:
        with open(path, encoding="utf-8") as stream:
            document = json.load(stream)
    except FileNotFoundError:
        return [], f"the recorded proxy list is not there ({path})"
    except (OSError, ValueError) as exc:
        return [], f"the recorded proxy list could not be read ({path}: {_words(exc)})"
    addresses = document.get("addresses") if isinstance(document, dict) else None
    if not isinstance(addresses, list) or not all(isinstance(a, str) and a.strip()
                                                  for a in addresses):
        return [], f"the recorded proxy list is not the shape the hive writes ({path})"
    return [_root_url(a) for a in addresses], ""


def _words(exc: BaseException) -> str:
    text = str(exc).strip()
    return text or type(exc).__name__


def _codex_config_addresses() -> list[str]:
    """The base URLs the codex CLI's own config.toml names, when this mind has
    one: codex dials whatever that file names, with the key from the
    environment, so the file is an address source the check covers (story
    1172, requirement 3). A file that cannot be read names nothing here — the
    CLI dials nothing from it either, and fails in its own words."""
    home = os.environ.get("CODEX_HOME", "").strip()
    if not home:
        return []
    try:
        import tomllib
        with open(os.path.join(home, "config.toml"), "rb") as stream:
            document = tomllib.load(stream)
    except (OSError, ValueError):
        return []
    found: list[str] = []
    providers = document.get("model_providers") if isinstance(document, dict) else None
    if isinstance(providers, dict):
        for block in providers.values():
            if isinstance(block, dict):
                base = block.get("base_url")
                if isinstance(base, str) and base.strip():
                    found.append(base.strip())
    return found


_LAST_INFERENCE_REFUSAL = ""


def _say_refusal(refusal: str) -> None:
    """The refusal in the log, once per distinct words, never the key."""
    global _LAST_INFERENCE_REFUSAL
    if refusal != _LAST_INFERENCE_REFUSAL:
        _LAST_INFERENCE_REFUSAL = refusal
        _log.error("%s", refusal)


def inference_refusal(environ: Mapping[str, str] | None = None,
                      runtime: Mapping[str, object] | None = None) -> str:
    """The plain words of why this mind's inference must not run, or "".

    Every address a mind's program reads — each base-address name in its
    environment, the env: block of its runtime.yaml, the provider_connection
    snapshot, the codex config — must be an address an administrator recorded
    as an inference proxy. An address that is present but not recorded, or a
    recorded list that could not be read while an address is present, refuses
    the key and says why (story 1172, requirements 2 and 3); it is never a
    quiet fall back to another key or address. With no address named anywhere
    there is nothing this check points at, and the mind's own doors are its
    business: the requirement binds the hive's programs, not the mind."""
    source = os.environ if environ is None else environ
    named: dict[str, str] = {}
    for name in INFERENCE_ADDRESS_NAMES:
        value = str(source.get(name) or "").strip()
        if value:
            named[name] = value
    declared = runtime or {}
    block = declared.get("env")
    if isinstance(block, Mapping):
        for name in INFERENCE_ADDRESS_NAMES:
            value = str(block.get(name) or "").strip()
            if value:
                named[name] = value
    snapshot = declared.get("provider_connection")
    if isinstance(snapshot, Mapping):
        base = str(snapshot.get("base_url") or "").strip()
        if base:
            named["provider_connection"] = base
    for index, value in enumerate(_codex_config_addresses(), start=1):
        # Every address the codex config names is checked, not only the first:
        # codex dials whichever provider a session names, so a recorded proxy
        # first and an outside address second would pass on the first and send
        # the key with the second (story 1172, requirement 3).
        named[f"codex config.toml (provider {index})"] = value
    if not named:
        return ""
    addresses, problem = recorded_inference(source)
    if problem:
        return (f"Inference is refused: {problem}. A mind's key is never sent "
                "to an address the hive has not recorded as an inference proxy.")
    recorded = set(addresses)
    for name, value in named.items():
        if _root_url(value) not in recorded:
            return (f"Inference is refused: {name} names {value}, which is not "
                    "a recorded inference proxy. A mind's key is never sent to "
                    "an address the hive has not recorded as one; an "
                    "administrator records the proxy, or the mind is moved "
                    "onto one, before inference runs.")
    return ""


#: The fixed label the gateway's credential for a mind is made under.
GATEWAY_CREDENTIAL_LABEL = b"hive-mind: what the gateway shows this mind, v1"


def gateway_credential(mind_key_value: str) -> str:
    """What the gateway shows a mind on every call, made from the mind's key.

    HMAC-SHA256 of a fixed label under the key, as hex: one way (the key
    cannot be got back from it), a different value for every key, and not the
    sha256 fingerprint the services keep to recognise the key, so what a reader
    of those tables finds opens nothing here. The gateway works it out when it
    sees the key (a registration made with it, the key being replaced); the mind
    works out the same value from the key it holds and compares. Nothing is
    stored on the mind. The same formula is in the gateway's `user_access`.
    """
    return hmac.new(str(mind_key_value).strip().encode("utf-8"),
                    GATEWAY_CREDENTIAL_LABEL, hashlib.sha256).hexdigest()


def shared_variable(mind: str) -> str:
    """The variable a shared env file holds this mind's one key under.

    A hyphen is not legal in a compose variable name, so it becomes an
    underscore, as it does in every other per-mind variable.
    """
    stem = str(mind).strip().replace("-", "_").upper()
    if not stem:
        raise ValueError("a mind's key variable needs the mind's name")
    return SHARED_PREFIX + stem


@dataclass
class _FileState:
    #: What the file looked like when it was last examined.
    stamp: tuple | None = None
    #: The last good key read from it; "" until one has been.
    good: str = ""
    #: The fault last logged for it, so a fault is logged once, not per request.
    logged: str = ""
    #: The fault found at `stamp`, if any, so an unchanged bad file is not re-read.
    problem: str = ""
    #: The refusal the last apply_environment ran under for this key, so a
    #: recorded list arriving after boot re-applies the environment without
    #: waiting for a key change or a restart (story 1172, D5 recovery). "" is
    #: the state of a mind nothing has been applied under yet and that names no
    #: unrecorded address, so the first refresh does not re-apply spuriously.
    applied_refusal: str = ""


_STATE: dict[str, _FileState] = {}
_STATE_LOCK = threading.RLock()


def _examine(path: str, state: _FileState) -> None:
    """Look at the file again only when it has changed (its stamp), and record
    what is in it. Never raises and never logs a key."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        state.stamp, state.problem = None, "the key file is not there"
        return
    except OSError as exc:
        state.stamp, state.problem = None, f"the key file cannot be read ({exc.strerror or exc})"
        return
    stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
    if stamp == state.stamp:
        return
    try:
        with open(path, encoding="utf-8") as stream:
            text = stream.read(8192)
    except (OSError, UnicodeDecodeError) as exc:
        state.stamp, state.problem = None, f"the key file cannot be read ({type(exc).__name__})"
        return
    value = text.strip()
    state.stamp = stamp
    if not value:
        state.problem = "the key file is empty"
    elif not KEY_SHAPE.fullmatch(value):
        state.problem = "the key file does not hold a key (wrong shape)"
    else:
        state.good, state.problem = value, ""


def refresh(environ: MutableMapping[str, str] | None = None) -> str:
    """Bring this mind's key up to date from its key file, and return it.

    With no `MIND_KEY_FILE` this changes nothing. With one, a good key in the
    file is set as `MIND_KEY` and re-applied to every per-service name when it
    differs from what the environment holds, so the next request, spawn or
    registration presents the new key. An optional inference key is refreshed
    independently from the sibling file. Cost when nothing changed: two `stat`.
    """
    target = os.environ if environ is None else environ
    path = str(target.get(KEY_FILE) or "").strip()
    if not path:
        return key(target)
    # One lock block for the whole of it: reading the file and applying what
    # was read are a single step, so a slower thread cannot apply an older key
    # over a newer one.
    with _STATE_LOCK:
        state = _STATE.setdefault(path, _FileState())
        _examine(path, state)
        problem, good = state.problem, state.good
        if problem and state.logged != problem:
            state.logged = problem
            if good:
                _log.error("%s: keeping the last good key", problem)
            elif key(target):
                _log.warning("%s: using MIND_KEY from the environment", problem)
            else:
                _log.error("%s and MIND_KEY is not set: this mind has no key", problem)
        elif not problem:
            state.logged = ""
        inference_path = os.path.join(os.path.dirname(path), INFERENCE_FILE_NAME)
        inference = _STATE.setdefault(inference_path, _FileState())
        _examine(inference_path, inference)
        # The recorded list can arrive after this mind booted (the console
        # writes it at start and on every change): when the refusal state
        # changes, the environment is re-applied, so the inference names are
        # withheld or set to match the list the hive holds now — a mind that
        # booted before the list was there resumes without a restart (story
        # 1172, requirement 8's start-and-answer, and D5's recovery).
        refusal = inference_refusal(target)
        if good and (key(target) != good
                     or (inference.good and target.get("MIND_PROXY_KEY") != inference.good)
                     or refusal != state.applied_refusal):
            target[KEY] = good
            apply_environment(target, inference_key=inference.good)
            state.applied_refusal = refusal
        return key(target)


def snapshot(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """A copy of the environment taken between two `refresh` updates, never in
    the middle of one: what a spawn hands its child."""
    source = os.environ if environ is None else environ
    with _STATE_LOCK:
        return dict(source)


def key(environ: Mapping[str, str] | None = None) -> str:
    """This mind's one key, or "" when it was started without one."""
    source = os.environ if environ is None else environ
    return str(source.get(KEY) or "").strip()


def resolve(environ: Mapping[str, str] | None, *legacy: str) -> str:
    """The one key if present, otherwise the first old variable that is set."""
    source = os.environ if environ is None else environ
    one = key(source)
    if one:
        return one
    for name in legacy:
        value = str(source.get(name) or "").strip()
        if value:
            return value
    return ""


def apply_environment(
    environ: MutableMapping[str, str] | None = None, *, inference_key: str = "",
) -> list[str]:
    """Set service credentials from the identity and optional inference key.

    Returns the names it set. With no `MIND_KEY` nothing is touched. With one,
    the current credentials override stale values in the environment. A mind
    whose environment points at an address the hive has not recorded as an
    inference proxy — or whose recorded list cannot be read — gets the gateway,
    memory store and tools names but never the inference ones: the key is not
    handed to an unchecked address, and the refusal is in the log in plain
    words (story 1172, requirements 2 and 3). The spawn paths check every
    address source, the runtime.yaml block included, and refuse with the same
    words; this is the second layer, over the environment itself.
    """
    target = os.environ if environ is None else environ
    one = key(target)
    if not one:
        return []
    refusal = inference_refusal(target)
    if refusal:
        _say_refusal(refusal)
        # Withhold the inference names, and take back any a previous apply
        # granted: a key handed out before the recorded list went away does not
        # stay in the environment pointing at an address the hive has not
        # recorded (story 1172, requirement 2). The gateway, memory store and
        # tools names are set below, so the one key still opens them.
        for name in INFERENCE + (PROVIDER_TOKEN, "ANTHROPIC_API_KEY"):
            target.pop(name, None)
        names = list(GATEWAY + MEMORY + TOOLS)
    else:
        names = list(GENERIC_NAMES)
        if str(target.get(PROVIDER_ENDPOINT) or "").strip():
            # A mind on a direct or custom provider: the key is the provider token
            # its harness is told to read (the compose names the endpoint only),
            # and, on an Anthropic-format provider that is not the hive's proxy,
            # the Anthropic key name too.
            names.append(PROVIDER_TOKEN)
            if (str(target.get("HIVE_PROVIDER_API") or "") == "anthropic"
                    and str(target.get("HIVE_PROVIDER_KIND") or "") != "proxy"):
                names.append("ANTHROPIC_API_KEY")
    for name in names:
        target[name] = one if name in GATEWAY + MEMORY + TOOLS else inference_key or one
    return names


def runtime_env(declared: Mapping[str, object] | None,
                environ: Mapping[str, str] | None = None) -> dict[str, object]:
    """A mind's `runtime.yaml` `env:` block, less any key it carries once the
    mind has its one key.

    Some minds keep their proxy key in plain text there. A spawn applies that
    block over the process environment, so left in it the old value would beat
    the one key and the mind would hold two. With a one key present the block's
    key-bearing names are dropped; without one the block is returned as is.
    """
    block = dict(declared or {})
    if not key(environ):
        return block
    source = os.environ if environ is None else environ
    credential_names = GENERIC_NAMES
    if str(source.get(PROVIDER_ENDPOINT) or "").strip():
        credential_names += (PROVIDER_TOKEN, "ANTHROPIC_API_KEY")
    return {name: value for name, value in block.items() if name not in credential_names}


def proactive_token(environ: Mapping[str, str] | None = None, started_with: str = "") -> str | None:
    """What the mind's own bot must present to collect proactive messages: the
    mind's own key, the same one the bot presents to the gateway. A bot holds
    no credential of its own.

    Read at each request (`refresh`), so a replaced key is the one asked for
    on the next poll. A mind started the old way (no key, no key file) keeps
    what it always compared against: the gateway value it was started with
    (`started_with`), until that mind moves to its key.
    """
    source = os.environ if environ is None else environ
    refresh(source)
    one = key(source)
    if one:
        return one
    if str(source.get(KEY_FILE) or "").strip():
        # Told where its key file is but nothing readable yet: a value nothing
        # can present, rather than the open route a mind with no credential has.
        return secrets.token_urlsafe(32)
    return started_with.strip() or None


def generic_environment(reference: str) -> dict[str, str]:
    """Every per-service name mapped to one value, for a compose file to carry.

    `reference` is the interpolation (`${MIND_KEY_WREN}`) or the value.
    """
    return {name: reference for name in GENERIC_NAMES}
