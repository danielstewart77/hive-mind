#!/usr/bin/env python3
"""Stop hook: capture what this turn taught into the hive's memory.

The last thing the user said and the last thing the mind answered are
classified in one structured call through the hive's inference proxy
(``/v1/chat/completions`` with a json_schema ``response_format``, the mind's
proxy key, the model ``HIVE_CLASSIFIER_MODEL``) against four independent
branches, and each branch that applies is written
to lucent (``/memory/store``, ``tier: contextual``, ``source: session``,
``mind_id`` this mind's UUID):

* feedback — a stable preference or correction, as data class ``feedback``;
* person — prose about a named person, kept only when the name resolves to
  exactly one Person node, as ``current-state`` tagged ``[About <Name>]``;
* tech — a durable fact about the system now or planned, as
  ``current-state`` or ``future-state``;
* self — the mind's own identity, which this sweep never writes.

A chunk the classifier says would be a typed graph node or edge is dropped:
structured facts are written by explicit skills, not by a sweep. A delegate's
turn is skipped, since every hook fires for it under the mind's identity.

The tools service is not involved: a hive installed without it captures
the same. A mind without a proxy address, key or classifier model captures
nothing and logs why. Every run is one
line in ``<state dir>/runs.jsonl``. The work runs detached, so the turn is
never held.
"""

from __future__ import annotations

import re
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import dsh_transcript  # noqa: E402
import hive_mind_env as hive  # noqa: E402
import save_notes  # noqa: E402

NAME = "auto_remember"

#: What a note calls each kind of memory that was not saved.
KIND_FEEDBACK = "a memory of a preference or correction"
KIND_PERSON = "a memory about a person"
KIND_TECH = "a memory about the system"
KIND_TURN = "the memory of the last turn"
_BRANCH_KIND = {"feedback": KIND_FEEDBACK, "person": KIND_PERSON, "tech": KIND_TECH}


def _note(kind: str, reason: str) -> None:
    """Leave a note for the mind's next message. This run is detached and cannot
    speak in its own turn. A note that cannot be left is logged, the one place
    left to say so."""
    if save_notes.self_started():
        return
    key = save_notes.conversation_key()
    if key is None:
        return
    try:
        save_notes.write_note(save_notes.notes_dir(), key, kind, reason)
    except OSError as exc:
        hive.log(NAME, f"a failed save could not be noted ({type(exc).__name__}): "
                       f"{kind}: {reason}")

SCHEMA = {
    "type": "object",
    "properties": {
        "feedback": {"type": "object", "properties": {
            "present": {"type": "boolean"}, "content": {"type": "string"},
            "reason": {"type": "string"}},
            "required": ["present", "content", "reason"], "additionalProperties": False},
        "person": {"type": "object", "properties": {
            "present": {"type": "boolean"}, "name": {"type": "string"},
            "prose": {"type": "string"}, "fits_schema": {"type": "boolean"},
            "reason": {"type": "string"}},
            "required": ["present", "name", "prose", "fits_schema", "reason"],
            "additionalProperties": False},
        "tech": {"type": "object", "properties": {
            "present": {"type": "boolean"},
            "data_class": {"type": "string", "enum": ["current-state", "future-state", ""]},
            "prose": {"type": "string"}, "fits_schema": {"type": "boolean"},
            "reason": {"type": "string"}},
            "required": ["present", "data_class", "prose", "fits_schema", "reason"],
            "additionalProperties": False},
        "self": {"type": "object", "properties": {
            "present": {"type": "boolean"}, "reason": {"type": "string"}},
            "required": ["present", "reason"], "additionalProperties": False},
    },
    "required": ["feedback", "person", "tech", "self"],
    "additionalProperties": False,
}

PROMPT = """Classify the conversation turn below against four branches. Branches are independent — set present=true for every branch that applies. Default to present=false for all four; most turns are routine work that should pass through cleanly.

## Branches

1. feedback — the turn contains a stable preference, correction, validated approach, or pushback on the agent that should shape future behavior. If present, write `content` per the feedback spec's "Chunk shape" (imperative rule + Why + How to apply, no transcript quoting).

2. person — the turn contains prose ABOUT a specific named person in the user's life (e.g. "Gary likes woodworking"). Set `name` to the person's first name. Set `prose` to a self-contained sentence about that person (do not quote the transcript). Set `fits_schema` true only if the fact would be a typed node/edge in the KG (a property like phone/email/employer, or an explicit relationship edge) — those belong in a structured graph write, NOT this sweep.

3. tech — the turn contains a durable fact about the system, codebase, configuration, or planned future state. Set `data_class` to "current-state" for facts about the present, "future-state" for plans/intentions. Set `prose` to a self-contained sentence stating the fact. Set `fits_schema` true only if the fact would be a typed KG node/edge (Device property, Mind property, etc.).

4. self — the turn is about the agent's own identity, voice, or behavior. Set present=true and skip content fields; this sweep does not store it.

When present=false for a branch, leave string fields empty and give a one-line reason. When fits_schema=true on person/tech, the sweep drops the chunk (structured facts are written by explicit skills) — but still report present=true so the routing log is accurate.

### Turn
{turn}

### Feedback spec
{spec}

### <kg-schema>
{schema}
### </kg-schema>
"""


def specs_dir() -> Path:
    """The data-class specs: ``SPECS_DIR``, else the repo the mind folder sits in."""
    named = os.environ.get("SPECS_DIR")
    return Path(named) if named else hive.MIND_DIR.parents[1] / "specs" / "data-classes"


def _text(entry: dict) -> str:
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text") or "" for b in content or []
                     if isinstance(b, dict) and b.get("type") == "text")


#: Where a handover ends and what the person said begins: the rule the mind
#: server puts after a handover, then the gateway's dated line (with recalled
#: memory between them on a new conversation's first message).
_HANDOVER_JOIN = re.compile(
    r"\n\n---\n\n(?:<context from memory>\n[\s\S]*?\n</context from memory>\n\n)?"
    r"\[[A-Za-z]+, [A-Za-z]+ [0-9]{1,2}, [0-9]{4} at "
    r"[0-9]{1,2}:[0-9]{2} [AP]M [^\]\n]*\]\n")


def without_handover(text: str) -> str:
    """What the person said, with a handover in front of it left out.

    Daniel, 2026-12-07: "Yes, leave the handover out". The first message after
    a rotation or a harness switch carries the whole handover ahead of the
    person's words. Every turn in it was judged when it happened, and one that
    size is more than the judging model can read. Only that exact join is cut:
    a message with no handover is returned as it came.
    """
    joins = list(_HANDOVER_JOIN.finditer(text))
    return text[joins[-1].end():] if joins else text


def last_exchange(entries: list[dict]) -> tuple[str, str]:
    """The last real user message and the last assistant text, in that order.

    A tool's result is a user entry too, and a pure tool call is an assistant
    one; neither carries text, so neither is mistaken for the exchange.
    """
    user = next((_text(e) for e in reversed(entries)
                 if e.get("type") == "user" and _text(e).strip()), "")
    user = without_handover(user)
    assistant = next((_text(e) for e in reversed(entries)
                      if e.get("type") == "assistant" and not e.get("isCompactSummary")
                      and _text(e).strip()), "")
    return user, assistant


def _schema_block(lucent_url: str, bearer: str) -> tuple[str, str]:
    """The shape of the memory store for the judging prompt, and the reason it
    could not be had (empty when it could)."""
    try:
        schema = hive.request("GET", f"{lucent_url}/graph/schema", bearer, timeout=5)
    except Exception as exc:  # noqa: BLE001 - judge without it, and say so
        return "", save_notes.why(exc)
    types = "\n".join(
        f"- {t.get('name')} ({t.get('kind')}) "
        f"required={','.join((t.get('schema') or {}).get('required') or [])} "
        f"optional={','.join((t.get('schema') or {}).get('optional') or [])}"
        for t in schema.get("types") or [])
    edges = "\n".join(
        f"- {e.get('name')} "
        + " | ".join(f"{p.get('from')}→{p.get('to')}" for p in e.get("endpoints") or [])
        for e in schema.get("edges") or [])
    return f"Node types:\n{types}\n\nEdge types:\n{edges}", ""


def _one_person(lucent_url: str, bearer: str, name: str) -> bool:
    reply = hive.request("POST", f"{lucent_url}/graph/query", bearer,
                         {"names": [name], "depth": 1}, timeout=5)
    result = (reply.get("results") or [{}])[0]
    if not isinstance(result, dict) or not result:
        raise RuntimeError("the memory store gave an entry that is not usable")
    if result.get("error"):
        # The store refuses one name inside a normal answer. That is a refusal,
        # not "no such person": the caller reports it.
        raise RuntimeError("the memory store refused to look up the name")
    matches = result.get("matches") or [{}]
    return result.get("count") == 1 and (matches[0].get("properties") or {}).get("type") == "Person"


def chunks(verdict: dict, person_resolves) -> list[tuple[str, str, str]]:
    """``(branch, data_class, content)`` for every branch worth storing."""
    out = []
    feedback = verdict.get("feedback") or {}
    if feedback.get("present") and (feedback.get("content") or "").strip():
        out.append(("feedback", "feedback", feedback["content"]))
    person = verdict.get("person") or {}
    name, prose = (person.get("name") or "").strip(), (person.get("prose") or "").strip()
    if person.get("present") and not person.get("fits_schema") and name and prose:
        if person_resolves(name):
            out.append(("person", "current-state", f"[About {name}] {prose}"))
    tech = verdict.get("tech") or {}
    if (tech.get("present") and not tech.get("fits_schema")
            and (tech.get("prose") or "").strip()
            and tech.get("data_class") in ("current-state", "future-state")):
        out.append(("tech", tech["data_class"], tech["prose"]))
    return out


#: How long the verdict is waited for. The local model server is one card
#: shared by every mind: the call can wait behind the longest running request
#: and be paused and resumed by the server, and neither is a failure.
CLASSIFY_TIMEOUT_SECONDS = 15 * 60
#: vLLM's scheduling priority for memory work: lower is served sooner, and
#: every request that is not memory work carries the default 0.
MEMORY_WORK_PRIORITY = -10


def classify(proxy_url: str, key: str, model: str, prompt: str) -> dict:
    """The classifier's verdict, from the proxy's chat route under SCHEMA."""
    reply = hive.request("POST", f"{proxy_url}/v1/chat/completions", key, {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "response_format": {"type": "json_schema", "json_schema": {
            "name": "turn_classification", "strict": True, "schema": SCHEMA}},
        "priority": MEMORY_WORK_PRIORITY,
    }, timeout=CLASSIFY_TIMEOUT_SECONDS)
    content = ((reply.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    verdict = json.loads(content)
    if not isinstance(verdict, dict):
        raise ValueError(f"the classifier answered {type(verdict).__name__}")
    return verdict


def _record(**fields: object) -> None:
    try:
        directory = hive.state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        with open(directory / "runs.jsonl", "a") as handle:
            handle.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                     **fields}) + "\n")
    except OSError:
        pass


def _clear_shown_notes(event: dict) -> None:
    """A turn ended normally: the failed-save notes its message showed are done
    with. A problem clearing them is logged, the one place left to say so."""
    if save_notes.self_started():
        return
    key = save_notes.conversation_key()
    if key is None:
        return
    try:
        problem = save_notes.clear_shown(save_notes.notes_dir(), key,
                                         str(event.get("session_id") or ""))
    except Exception as exc:  # noqa: BLE001
        problem = f"clearing failed-save notes failed ({type(exc).__name__})"
    if problem:
        hive.log(NAME, problem)


def capture(event: dict) -> list[str]:
    """Classify this turn and store what applies; the stored entry ids."""
    sid = str(event.get("session_id") or "")
    raw = str(event.get("transcript_path") or "")
    if not raw:
        return []
    origin = dsh_transcript.log_origin(Path(raw))
    if origin == "delegate":
        return []
    if origin == "unknown" and not Path(raw).is_file():
        return []   # no log yet: the first turn of a conversation
    # "unknown" with a log that is there is a log nobody could read: a failed
    # save, told to the mind, never taken for a delegate's turn and dropped.
    path = dsh_transcript.resolve(event)
    if origin == "unknown" and path is None and not dsh_transcript.LAST_PROBLEM:
        dsh_transcript.LAST_PROBLEM = dsh_transcript.why_unreadable(Path(raw))
    if path is None:
        _record(session_id=sid, status="fail", reason="unreadable-transcript")
        _note(KIND_TURN, "the record of the turn could not be read"
                         + (f": {dsh_transcript.LAST_PROBLEM}" if dsh_transcript.LAST_PROBLEM else ""))
        return []
    entries = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    user, assistant = last_exchange(entries)
    if not user and not assistant:
        _record(session_id=sid, status="skip", reason="no-content")
        return []
    mind_id = os.environ.get("MIND_ID", "")
    proxy_url, proxy_key = hive.proxy()
    model = os.environ.get("HIVE_CLASSIFIER_MODEL", "").strip()
    lucent_url, bearer = hive.lucent()
    missing = [name for name, have in (
        ("this mind has no identity set", mind_id),
        ("this mind has no address for the inference proxy", proxy_url),
        ("this mind has no key for the inference proxy", proxy_key),
        ("no model is named for judging what to save", model),
        ("this mind has no address for the memory store", lucent_url)) if not have]
    if missing:
        _record(session_id=sid, status="fail", reason="no-classifier-or-memory",
                missing=missing)
        _note(KIND_TURN, "; ".join(missing))
        return []
    try:
        spec = (specs_dir() / "feedback.md").read_text()
    except OSError:
        spec = ""
    schema_block, schema_problem = _schema_block(lucent_url, bearer)
    if schema_problem:
        _note(KIND_TURN, f"the memory store's shape could not be fetched "
                         f"({schema_problem}), so the judging of this turn ran without it")
    prompt = PROMPT.format(turn=f"## User\n{user}\n\n## Assistant\n{assistant}\n",
                           spec=spec, schema=schema_block)
    try:
        verdict = classify(proxy_url, proxy_key, model, prompt)
    except Exception as exc:  # noqa: BLE001
        _record(session_id=sid, status="fail", reason="classifier", error=str(exc))
        # Never "nothing worth saving": the judge did not answer.
        _note(KIND_TURN, "the model that judges what is worth saving gave no usable "
                         f"answer ({save_notes.why(exc)})")
        return []

    failed = False

    def resolves(name: str) -> bool:
        nonlocal failed
        try:
            return _one_person(lucent_url, bearer, name)
        except Exception as exc:  # noqa: BLE001 - not a match, and not silent either
            failed = True
            _record(session_id=sid, status="fail", reason="graph-unreachable", branch="person")
            _note(KIND_PERSON, "the memory store could not say who the person is "
                               f"({save_notes.why(exc)})")
            return False

    stored = []
    for branch, data_class, content in chunks(verdict, resolves):
        try:
            reply = hive.request("POST", f"{lucent_url}/memory/store", bearer, {
                "content": content, "data_class": data_class, "tier": "contextual",
                "mind_id": mind_id, "source": "session"}, timeout=30)
        except Exception as exc:  # noqa: BLE001
            _record(session_id=sid, status="fail", reason="lucent-write", branch=branch,
                    error=str(exc))
            failed = True
            _note(_BRANCH_KIND.get(branch, KIND_TURN), save_notes.why(exc))
            continue
        entry = reply.get("id") or reply.get("existing_id") or ""
        if not entry:
            # Said "saved" but named nothing that was saved: a failure.
            _record(session_id=sid, status="fail", reason="no-entry-id", branch=branch)
            failed = True
            _note(_BRANCH_KIND.get(branch, KIND_TURN),
                  "the memory store said it saved it but named nothing that was saved")
            continue
        _record(session_id=sid, status="pass", branch=branch, data_class=data_class,
                entry_id=entry, deduped=bool(reply.get("deduped")))
        stored.append(str(entry))
    if not stored and not failed:
        _record(session_id=sid, status="discard",
                reason=(verdict.get("feedback") or {}).get("reason") or "")
    return stored


def main() -> None:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        return
    if not isinstance(event, dict) or not event.get("transcript_path"):
        return
    hive.load_env()
    _clear_shown_notes(event)
    if not hive.detach():
        return
    try:
        capture(event)
    except Exception as exc:  # noqa: BLE001 — a hook never fails the turn
        hive.log(NAME, f"exception: {exc!r}")
        _note(KIND_TURN, f"the save stopped on an unexpected error ({type(exc).__name__})")
    os._exit(0)


if __name__ == "__main__":
    main()
