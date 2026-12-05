#!/usr/bin/env python3
"""UserPromptSubmit hook — inject standing rules + similarity-relevant memory + known-persons cue.

Three unconditional reads from lucent on every user turn:

1. ``/memory/list?tier=standing`` — every standing-tier row (filtered
   client-side to this mind's UUID + the ``shared`` sentinel). These
   are the always-on behavior rules; emitted as ``<standing-rules>``.
2. ``POST /memory/retrieve`` (body, never a query string — a prompt
   in a URL lands in Zeek's http.log and Loki verbatim) — top-3 similarity matches across the entire
   hive corpus (no mind_id, no data_class filter), score>=0.50.
   Emitted as ``<relevant-memory>``.
3. ``POST /graph/query`` (body) carrying every candidate name in the
   prompt at once —
   for each name that resolves to exactly one Person node, pull
   scalar properties and the list of edge types present (no targets).
   Emitted as ``<known-persons>`` cue so the agent knows what KG data
   is available without dumping the full one-hop subgraph.

All blocks concatenated into a single ``systemMessage`` payload.
Short timeouts, unconditional, never blocking the message. A fetch that fails is
named in a notice that comes first, in this same message; nothing else is
swallowed.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request

_MIND_NAME = os.environ.get("MIND_NAME", "")
#: Present in every Docker container and nowhere else.
_IN_CONTAINER = os.path.exists("/.dockerenv")
MIND_ROOT = (
    os.environ.get("MIND_ROOT")
    # A mind on its own machine has its folder as the project it was installed in:
    # HIVE_PROJECT_DIR, or the older <NAME>_PROJECT_ROOT an edge mind's own hook
    # copies read.
    or (not _IN_CONTAINER and (os.environ.get("HIVE_PROJECT_DIR")
                               or (os.environ.get(f"{_MIND_NAME.upper()}_PROJECT_ROOT")
                                   if _MIND_NAME else None)))
    or (f"/usr/src/app/minds/{_MIND_NAME}" if _MIND_NAME else "/usr/src/app")
)

# ---------------------------------------------------------------------------
# A fetch that fails is never silent. It is told to the mind, in this same
# message, in plain words. An honest empty answer is not a failure.
# ---------------------------------------------------------------------------

#: What the notice calls each of the three fetches.
RULES = "your behaviour rules"
SEARCH = "the memory search against the user's message"
PEOPLE = "the lookup of the people the message names"

#: The most of the store's own words one reason may carry.
_REASON_CAP = 200

#: The whole program gives up and reports before the harness stops it for being
#: slow. The harness allows this long; the three fetches could add up to more.
HARNESS_LIMIT_SECONDS = 200
DEADLINE_SECONDS = 4

#: How long the memory search may take, within the program's own time. The
#: search needs the message turned into a vector by the hive's shared embedding
#: service, which answers one request at a time: measured on 29 November 2026,
#: a message after a quiet spell took 3.8 seconds and the same search once warm
#: 0.03. The old two-second limit reported those cold answers as failures. The
#: limit is now what is left of the program's own four seconds, never more.
SEARCH_SECONDS = DEADLINE_SECONDS

#: A message that has to be searched in pieces gets more time, because every piece is
#: a search of its own: the program's own time is DEADLINE_SECONDS plus this much
#: for each piece after the first, never more than MAX_DEADLINE_SECONDS. Measured on
#: 29 November 2026 against the live store: a piece of 8,000 bytes takes 0.45
#: seconds as ordinary prose and 1.8 as dense digits and symbols; this allows 4,
#: more than twice the slowest. The harness's own limit on the program must be at
#: least MAX_DEADLINE_SECONDS plus a few seconds for a message that long to be
#: searched in full; where it is lower the harness stops the program first.
PER_PIECE_SECONDS = 4
MAX_DEADLINE_SECONDS = 180

#: The longest one request to the store may be waited for, however much time is left.
ATTEMPT_CAP_SECONDS = 20


class Failed(Exception):
    """A fetch that did not give an answer; the message is the reason. `kind` says
    which sort it was, so the program can tell a slow store from a store that is
    not there from a store that said no: "timeout", "unreachable", "refused" or
    "error"."""

    def __init__(self, message: str = "", kind: str = "error"):
        super().__init__(message)
        self.kind = kind


def _kind(exc: BaseException) -> str:
    import socket
    import urllib.error
    if isinstance(exc, Failed):
        return exc.kind
    if isinstance(exc, urllib.error.HTTPError):
        return "refused"
    if isinstance(exc, (socket.timeout, TimeoutError)) or (
            isinstance(exc, urllib.error.URLError)
            and isinstance(exc.reason, (socket.timeout, TimeoutError))):
        return "timeout"
    if isinstance(exc, urllib.error.URLError):
        return "unreachable"
    return "error"


class Budget:
    """What is left of the program's own time, so it reports before it is
    stopped. Time is injected so a test drives it."""

    def __init__(self, seconds: float, clock=None):
        import time as _time
        self._clock = clock or _time.monotonic
        self.seconds = seconds
        self._end = self._clock() + seconds

    def left(self) -> float:
        return self._end - self._clock()

    def timeout(self, wanted: float) -> float:
        left = self.left()
        if left <= 0:
            raise Failed("the program ran out of its own time before it could ask", "timeout")
        return min(wanted, left)


def _reason_from(exc, detail: str, bearer: str = "") -> str:
    """Why the store answered with an error, in words, from the store's own `detail`."""
    if not detail:
        try:
            body = json.loads(exc.read(2000).decode())
            detail = str(body.get("detail") or "") if isinstance(body, dict) else ""
        except Exception:
            detail = ""
    if exc.code in (401, 403):
        text = f"the memory store refused this mind's key ({exc.code})"
    else:
        text = f"the memory store answered with an error ({exc.code})"
    if detail:
        text += f": {' '.join(detail.split())}"
    if bearer:
        text = text.replace(bearer, "")
    return text if len(text) <= _REASON_CAP else text[:_REASON_CAP].rstrip() + "…"


def _reason(exc: BaseException, bearer: str = "") -> str:
    """Why a request failed, in words a person can act on. Never a key."""
    import socket
    import urllib.error
    if isinstance(exc, Failed):
        text = str(exc)
    elif isinstance(exc, urllib.error.HTTPError):
        return _reason_from(exc, "", bearer)
    elif isinstance(exc, (socket.timeout, TimeoutError)) or (
            isinstance(exc, urllib.error.URLError)
            and isinstance(exc.reason, (socket.timeout, TimeoutError))):
        text = "the memory store did not answer in time"
    elif isinstance(exc, urllib.error.URLError):
        text = "the memory store could not be reached"
    elif isinstance(exc, ValueError):
        text = "the memory store sent an answer that could not be read"
    else:
        text = f"the fetch failed unexpectedly ({type(exc).__name__})"
    if bearer:
        text = text.replace(bearer, "")
    return text if len(text) <= _REASON_CAP else text[:_REASON_CAP].rstrip() + "…"


def _bound_next_read(resp, budget: "Budget | None") -> None:
    """Make the next wait for bytes last no longer than the time left, so one
    read cannot outlast the total limit by waiting out its own timeout."""
    if budget is None:
        return
    left = budget.left()
    if left <= 0:
        raise Failed("the memory store did not finish answering in time")
    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        sock.settimeout(left)


def _read_body(resp, budget: "Budget | None", limit: int | None) -> bytes:
    """The answer's bytes, checking the program's total time between reads, so
    a store that sends a few bytes at a time cannot hold the message for ever."""
    parts: list[bytes] = []
    total = 0
    while True:
        if budget is not None and budget.left() <= 0:
            raise Failed("the memory store did not finish answering in time")
        want = 4096 if limit is None else min(4096, limit - total)
        if want <= 0:
            break
        _bound_next_read(resp, budget)
        chunk = resp.read1(want) if hasattr(resp, "read1") else resp.read(want)
        if not chunk:
            break
        parts.append(chunk)
        total += len(chunk)
    return b"".join(parts)


def _fetch_json(req, timeout: float, budget: "Budget | None", bearer: str = "",
                limit: int | None = None):
    """The decoded JSON answer of one request, or ``Failed`` with the reason."""
    try:
        wait = budget.timeout(timeout) if budget else timeout
        with urllib.request.urlopen(req, timeout=wait) as resp:
            raw = _read_body(resp, budget, limit)
        return json.loads(raw.decode())
    except Failed:
        raise
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = json.loads(exc.read(2000).decode())
            detail = str(body.get("detail") or "") if isinstance(body, dict) else ""
        except Exception:
            detail = ""
        if exc.code == 422 and detail.startswith("FULL_READ:"):
            raise Failed(detail[len("FULL_READ:"):].strip(), "full") from exc
        raise Failed(_reason_from(exc, detail, bearer), "refused") from exc
    except Exception as exc:
        raise Failed(_reason(exc, bearer), _kind(exc)) from exc


def failure_notice(failures: dict[str, str], *, nothing_added: bool = True) -> str:
    """The short plain-words notice that goes first in the message's context.

    ``nothing_added`` is true when each thing named is something the message is
    missing; a notice about a fault that may not have cost the message anything
    does not say so."""
    lines = ["<memory-read-failure>",
             "On this message the hive could not fetch part of what it adds to "
             "your context:" if nothing_added else
             "On this message the hive found a fault in how it reaches its memory:"]
    lines += [f"- {what}: {why}" for what, why in failures.items()]
    lines.append(("Nothing is added for those. " if nothing_added else "") +
                 "This is a fault, not how things are meant to be. Say so to the "
                 "user in your reply so it can be fixed.")
    lines.append("</memory-read-failure>")
    return "\n".join(lines)


# Capitalized tokens that are common English words / pronouns / sentence-starters,
# never actual person names worth a KG round-trip.
_NAME_STOPWORDS = {
    "I", "I'd", "I'll", "I'm", "I've", "It", "It's", "Its", "He", "She", "They",
    "We", "You", "Your", "My", "Me", "Mine", "His", "Her", "Their", "Our",
    "A", "An", "The", "Yes", "No", "OK", "Okay", "Now", "Then", "And", "But",
    "Or", "If", "So", "What", "When", "Where", "Why", "How", "Who", "Which",
    "This", "That", "These", "Those", "Here", "There", "Today", "Tomorrow",
    "Yesterday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
    "Saturday", "Sunday",
}


# The hook treats every capitalised word as a candidate, so a pasted file or
# a block of log lines yields hundreds. They go to lucent in one request, and
# the ceiling matches the route's so the two cannot disagree about which
# prompts are answerable. Candidates dedupe case-insensitively because the
# store matches COLLATE NOCASE: "Claude" and "CLAUDE" are one lookup, and
# counting them separately would spend the ceiling on the same query twice.
_MAX_CANDIDATES = 256

# A name longer than the route will look up is dropped here rather than sent.
# The route answers it as its own refusal, but there is no reason to spend a
# slot in the request on a token that cannot be a name — a pasted sequence or
# a long generated identifier tokenises into one.
_MAX_NAME_CHARS = 200

# A batch answer is bounded here as well as by the ceiling on what is asked:
# the route traverses as deep as it is told to, and an unbounded read inside a
# hook that gates prompt submission is a pane frozen with nothing on screen.
_MAX_RESPONSE_BYTES = 8 * 1024 * 1024


def _candidate_names(prompt: str) -> tuple[list[str], int]:
    """Extract capitalized words that might be person first names.

    Heuristic: any word starting with an uppercase letter, stripped of
    surrounding punctuation, minus the stopword list. Sentence-initial
    caps are still included — we'd rather pay a few extra KG lookups
    than miss a name at the start of a turn. False positives drop out
    when a name resolves to something other than exactly one Person.

    Returns the candidates and the number of distinct further candidates the
    ceiling excluded, so the caller can say the list is partial. Over the
    ceiling the kept ones come from both ends of the prompt, not the first
    N in token order.
    """
    if not prompt:
        return [], 0
    tokens = re.findall(r"[A-Za-z][A-Za-z'\-]*", prompt)
    seen: list[str] = []
    seen_set: set[str] = set()
    dropped = 0
    for tok in tokens:
        if not tok or not tok[0].isupper():
            continue
        if tok in _NAME_STOPWORDS:
            continue
        if len(tok) > _MAX_NAME_CHARS:
            continue
        key = tok.lower()
        if key in seen_set:
            continue
        seen.append(tok)
        seen_set.add(key)
    if len(seen) <= _MAX_CANDIDATES:
        return seen, 0
    # A prompt over the ceiling is a paste with a question at one end of it,
    # and the question carries the names the turn is actually about. Keeping
    # the first N in token order drops exactly those when the paste comes
    # first: measured live, a pasted module followed by "what did Maurice
    # say" lost Maurice and kept a name that happened to appear early inside
    # the paste. Both ends survive instead.
    head = _MAX_CANDIDATES // 2
    tail = _MAX_CANDIDATES - head
    return seen[:head] + seen[-tail:], len(seen) - _MAX_CANDIDATES


def _query_persons(
    lucent_url: str, auth: dict[str, str], names: list[str],
    budget: "Budget | None" = None,
) -> dict[str, dict]:
    """Resolve every candidate name in one request; keep the lone Persons.

    A name is kept when it resolves to exactly one node and that node is a
    Person. A miss, an ambiguous name, an Organization — all drop out, which
    is what makes the capitalised-word heuristic safe to be greedy with.

    The names travel in the body. On a query string they landed verbatim in
    Zeek's http.log, in uvicorn's access log and in Loki, where the sentinel
    read the hive's own people back as network events.
    """
    if not names:
        return {}
    payload = json.dumps({"names": names}).encode()
    headers = dict(auth)
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{lucent_url}/graph/query", data=payload, headers=headers, method="POST"
    )
    # Bounded: one name at depth 1 is a few KB, but the route will traverse as
    # deep as it is asked to, and an unbounded read on a prompt-gating hook is
    # a frozen pane with nothing on screen.
    body = _fetch_json(req, 5, budget, limit=_MAX_RESPONSE_BYTES)
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise Failed("the memory store sent an answer that could not be read")
    kept: dict[str, dict] = {}
    for entry in body.get("results") or []:
        if not isinstance(entry, dict) or entry.get("count") != 1:
            continue
        matches = entry.get("matches") or []
        if len(matches) != 1:
            continue
        props = matches[0].get("properties") or {}
        if props.get("type") != "Person":
            continue
        kept[entry.get("entity") or ""] = matches[0]
    return kept


def _key_file_state() -> tuple[str, str]:
    """``(key, problem)``: the key the file ``MIND_KEY_FILE`` holds, or "" and, when a
    file is named, why it could not be used, in plain words. ``("", "")`` when no file
    is named. Never the key in the problem."""
    path = os.environ.get("MIND_KEY_FILE", "").strip()
    if not path:
        return "", ""
    try:
        with open(path, encoding="utf-8") as stream:
            value = stream.readline().strip()
    except (OSError, UnicodeDecodeError) as exc:
        return "", "it could not be read"
    if re.fullmatch(r"[A-Za-z0-9._~+/=-]{8,4096}", value):
        return value, ""
    return "", "it does not hold a key"


def _mind_key() -> str:
    """The mind's one key: the file ``MIND_KEY_FILE`` names when it holds a key, else
    ``MIND_KEY``, else "". Read at every run, so a key replaced on the machine is the
    mind's key at its next message. A file that cannot be used is not used; the mind
    is told so in that message (``_key_file_notice``)."""
    key, _problem = _key_file_state()
    return key or os.environ.get("MIND_KEY", "").strip()


def _key_file_notice() -> str:
    """The mind's context for a key file that is named and cannot be used, whether or
    not another key then lets the message through. "" when there is nothing wrong."""
    _key, problem = _key_file_state()
    if not problem:
        return ""
    if os.environ.get("MIND_KEY", "").strip():
        why = f"{problem}; the key from this mind's environment was used instead"
    else:
        why = f"{problem}, and this mind has no key of its own in its environment, so an older service key was used if it has one, and nothing could be fetched or saved if it has none"
    return failure_notice({"the file that holds this mind's key": why}, nothing_added=False)


def _load_env() -> None:
    env_path = os.path.join(MIND_ROOT, ".env")
    if not os.path.isfile(env_path):
        return
    with open(env_path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def _read_event() -> dict:
    """The hook event. One that cannot be read is an error, not an empty one."""
    raw = sys.stdin.read()
    if not raw.strip():
        raise ValueError("the hook was handed no event at all")
    event = json.loads(raw)
    if not isinstance(event, dict):
        raise ValueError("the hook event is not a record")
    return event


def _extract_prompt(event: dict) -> str:
    """Pull the user prompt out of the hook event. Harness shape varies; a
    shape with no place a prompt could be is an error, not an empty prompt."""
    keys = ("userMessage", "user_prompt", "prompt", "message")
    seen = False
    for key in keys:
        if key in event:
            seen = True
            v = event[key]
            if isinstance(v, str) and v.strip():
                return v
    tool_input = event.get("tool_input")
    if isinstance(tool_input, dict):
        for key in ("userMessage", "user_prompt", "prompt"):
            if key in tool_input:
                seen = True
                v = tool_input[key]
                if isinstance(v, str) and v.strip():
                    return v
    if not seen:
        raise ValueError("the hook event has no place a message could be in")
    return ""


_COLD_START = ("After a quiet spell its embedding model is slow to wake, so this is most "
               "likely a cold start and the next message should be fast")


def _search_with_one_retry(req, budget: "Budget | None"):
    """The search's answer. A try that gets no answer in time, or cannot connect, is
    made once more, and only after it has failed (a second request alongside a
    slow one would double the load on the shared embedding service just when it is
    waking). A store that answered with an error (a refused key, a refused query,
    a text too long to read whole) is not asked again."""
    def left() -> float:
        return budget.left() if budget is not None else SEARCH_SECONDS

    failures: list[Failed] = []
    for attempt in (1, 2):
        if left() <= 0.3:
            raise Failed("the program ran out of its own time", "budget")
        wait = min(ATTEMPT_CAP_SECONDS, left() * (0.5 if attempt == 1 else 1.0))
        try:
            return _fetch_json(req, wait, budget)
        except Failed as exc:
            if exc.kind not in ("timeout", "unreachable"):
                raise
            failures.append(exc)
    if any(f.kind == "timeout" for f in failures):
        raise Failed("the memory store did not answer in time, on two tries", "timeout")
    raise Failed("the memory store could not be reached, on two tries: it is down, "
                 "or this mind has the wrong address for it", "unreachable")


def _retrieve(lucent_url: str, auth: dict[str, str], *, query: str,
              k: int, min_score: float,
              budget: "Budget | None" = None) -> list[dict]:
    payload = json.dumps({
        "query": query,
        "k": k,
        "min_score": min_score,
    }).encode()
    url = f"{lucent_url}/memory/retrieve"
    req = urllib.request.Request(
        url,
        data=payload,
        headers={**auth, "Content-Type": "application/json"},
        method="POST",
    )
    body = _search_with_one_retry(req, budget)
    memories = body.get("memories") if isinstance(body, dict) else None
    if not isinstance(memories, list):
        raise Failed("the memory store sent an answer that could not be read")
    return memories


def _load_standing(lucent_url: str, auth: dict[str, str], *,
                   mind_id: str, budget: "Budget | None" = None) -> list[dict]:
    """Pull all standing-tier rows for this mind + the ``shared`` sentinel."""
    params = urllib.parse.urlencode({"tier": "standing", "limit": 100})
    url = f"{lucent_url}/memory/list?{params}"
    req = urllib.request.Request(url, headers=auth, method="GET")
    body = _fetch_json(req, 2, budget)
    entries = body.get("entries") if isinstance(body, dict) else None
    if not isinstance(entries, list):
        raise Failed("the memory store sent an answer that could not be read")
    keep = {mind_id, "shared"} if mind_id else {"shared"}
    return [e for e in entries if e.get("mind_id") in keep]


def _bullets(rows: list[dict]) -> str:
    return "\n".join(
        f"- {(r.get('content') or '').strip()}"
        for r in rows
        if (r.get("content") or "").strip()
    )


_PERSON_HIDE_KEYS = {
    "name", "type", "superseded", "created_at", "updated_at",
}


def _format_person(match: dict) -> str:
    props = match.get("properties") or {}
    name = props.get("name") or props.get("first_name") or "?"
    prop_pairs = [
        f"{k}={v}"
        for k, v in props.items()
        if k not in _PERSON_HIDE_KEYS and v not in (None, "", False)
    ]
    prop_pairs.sort()
    edge_types = sorted({
        via.get("type")
        for conn in (match.get("connections") or [])
        for via in (conn.get("via") or [])
        if via.get("type")
    })
    prop_str = ", ".join(prop_pairs) if prop_pairs else "(none)"
    edge_str = ", ".join(edge_types) if edge_types else "(none)"
    return (
        f"- {name} (Person)\n"
        f"  properties: {prop_str}\n"
        f"  edges_available: {edge_str}"
    )


def _known_persons_block(lucent_url: str, auth: dict[str, str], prompt: str,
                         budget: "Budget | None" = None) -> str:
    """Render one entry per person the prompt named, each person once.

    Dedupe is by node name: a turn naming someone by both first and last name
    resolves both to the same node, and rendering them separately is how the
    same person used to arrive in the cue two and three times over.

    A prompt past the candidate ceiling says so. The cue is a claim about who
    the prompt mentioned, and one that quietly covers the first 256 words is
    a claim it cannot support — silently, on exactly the pasted-document
    prompts most likely to name someone.
    """
    candidates, dropped = _candidate_names(prompt)
    if not candidates:
        return ""
    resolved = _query_persons(lucent_url, auth, candidates, budget)
    seen_nodes: set[str] = set()
    rendered: list[str] = []
    for name in candidates:
        match = resolved.get(name)
        if match is None:
            continue
        node_name = (match.get("properties") or {}).get("name") or name
        if node_name in seen_nodes:
            continue
        seen_nodes.add(node_name)
        rendered.append(_format_person(match))
    if dropped:
        rendered.append(
            f"({dropped} further capitalised words in this prompt were not "
            f"looked up — the prompt is past the candidate ceiling)"
        )
    if not rendered:
        return ""
    return "<known-persons>\n" + "\n".join(rendered) + "\n</known-persons>"


#: The harness replaces any one hook's output past 10,000 characters with a
#: short preview and a file path, so the rules travel in pieces, each under it.
STANDING_CHUNK_CHARS = 9000


def _state_dir() -> str:
    return os.environ.get("STANDING_STATE_DIR") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), ".state", "standing")


def _setup() -> tuple[str, str, dict[str, str], str]:
    _load_env()
    # What the mind was handed wins. Otherwise a container names the hive's memory
    # store as the hive's network does, and a mind on its own machine asks the port
    # its store listens on there.
    lucent_url = (os.environ.get("LUCENT_URL") or os.environ.get("LUCENT_URL_SELF")
                  or ("http://hive-lucent:8424" if _IN_CONTAINER else "http://127.0.0.1:8425"))
    bearer = _mind_key() or os.environ.get("LUCENT_BEARER_TOKEN", "")
    return lucent_url, bearer, ({"Authorization": f"Bearer {bearer}"} if bearer else {}), \
        os.environ.get("MIND_ID", "")


def _no_key_notice(*whats: str) -> str:
    why = "this mind has no key to present to the memory store"
    return failure_notice({w: why for w in whats})


#: The memory store refuses a search query over 65,536 bytes, and its embedding
#: model reads only the first 8,191 tokens of what it is given and ignores the rest
#: (dense text such as digits and symbols is about 1.2 bytes a token, so a query
#: over about 9,800 bytes can be silently cut). No part of a message may be left out
#: of the search (Daniel, 29 November 2026: "there is zero cutoff"), so a message
#: over PIECE_BYTES is split into pieces of about PIECE_BYTES, each ending at a
#: paragraph, line or sentence break where there is one, each starting OVERLAP_BYTES
#: before the last one ended so nothing is lost at a join; every piece is searched,
#: one after another (the shared embedding service answers one request at a time, so
#: asking in parallel would only starve every other mind), and the answers are
#: merged by relevance without repeats. The store also says plainly when it read a
#: full 8,191 tokens; that piece is then split in two and each half searched. If the
#: program's time runs out first, or a piece fails, the mind is told exactly which
#: parts were and were not searched.
WHOLE_BYTES = 8000
PIECE_BYTES = 8000
OVERLAP_BYTES = 400
#: A piece the store still reports as too full to read whole is split no smaller than this.
SMALLEST_PIECE_BYTES = 600

_BREAKS = (b"\n\n", b"\n", b". ", b"? ", b"! ", b"; ", b", ", b" ")


def _char_start(raw: bytes, at: int) -> int:
    """`at`, moved forward to where a character begins."""
    while at < len(raw) and (raw[at] & 0xC0) == 0x80:
        at += 1
    return at


def _split_message(text: str, size: int = PIECE_BYTES,
                   overlap: int = OVERLAP_BYTES) -> list[tuple[int, int, str]]:
    """``[(first byte, last byte + 1, text)]`` pieces that together cover every
    byte of the message, each about `size` bytes, each overlapping the one before
    by `overlap` bytes. A message that fits in one piece is one piece."""
    raw = text.encode("utf-8")
    if len(raw) <= size:
        return [(0, len(raw), text)]
    pieces: list[tuple[int, int, str]] = []
    start = 0
    while True:
        target = start + size
        if target >= len(raw):
            end = len(raw)
        else:
            end = 0
            window_start = start + size // 2
            for mark in _BREAKS:
                found = raw.rfind(mark, window_start, target)
                if found != -1:
                    end = found + len(mark)
                    break
            if not end:
                end = target
                while end > window_start and (raw[end] & 0xC0) == 0x80:
                    end -= 1
        pieces.append((start, end, raw[start:end].decode("utf-8", errors="replace")))
        if end >= len(raw):
            return pieces
        start = _char_start(raw, max(end - overlap, start + 1))


def _search_order(count: int) -> list[int]:
    """The last piece first (a long message's question is at its end), then the
    first, then the rest in order."""
    if count <= 1:
        return list(range(count))
    return [count - 1, *range(count - 1)]


def _relevance(row: dict) -> float:
    debug = row.get("debug") or {}
    for value in (row.get("score"), debug.get("cosine")):
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def _merge(rows: list[dict], k: int) -> list[dict]:
    """The most relevant rows of all the pieces, each memory once."""
    best: dict[str, dict] = {}
    for row in rows:
        key = (row.get("content") or "").strip()
        if key and (key not in best or _relevance(row) > _relevance(best[key])):
            best[key] = row
    return sorted(best.values(), key=_relevance, reverse=True)[:k]


def _part(piece: tuple[int, int, str], number: int, count: int) -> str:
    return f"part {number} of {count} (bytes {piece[0]:,} to {piece[1]:,})"


def _seconds_for(prompt: str) -> float:
    """The program's own time for this message: more for a long one, a piece at a time."""
    pieces = len(_split_message(prompt))
    return min(MAX_DEADLINE_SECONDS, DEADLINE_SECONDS + PER_PIECE_SECONDS * (pieces - 1))


def _search_part(text: str, search_piece, budget: "Budget | None") -> list[dict]:
    """The rows for one part. A part the store says it read in full, and so may not
    have read to its end, is split in two and each half searched."""
    if budget is not None and budget.left() <= 0.3:
        raise Failed("the program ran out of its own time", "budget")
    try:
        return search_piece(text)
    except Failed as exc:
        if exc.kind != "full":
            raise
        if len(text.encode("utf-8")) <= SMALLEST_PIECE_BYTES:
            raise Failed("even a small piece was reported as more than the search model "
                         "can read: " + str(exc), "full")
        half = len(text.encode("utf-8")) // 2 + OVERLAP_BYTES
        rows: list[dict] = []
        for _, _, piece in _split_message(text, size=half, overlap=OVERLAP_BYTES):
            rows.extend(_search_part(piece, search_piece, budget))
        return rows


def _search_all(prompt: str, search_piece, budget: "Budget | None", k: int,
                bearer: str = "") -> tuple[list[dict], str]:
    """``(memories, problem)``: the memories most like the whole message, and, when
    some of it could not be searched, a plain-words account of what was and was
    not. ``problem`` is empty when every part was searched."""
    pieces = _split_message(prompt)
    count = len(pieces)
    done: list[int] = []
    rows: list[dict] = []
    why = ""
    for index in _search_order(count):
        try:
            rows.extend(_search_part(pieces[index][2], search_piece, budget))
        except Exception as exc:  # noqa: BLE001 - named in the notice
            kind = getattr(exc, "kind", "")
            if kind == "budget":
                why = (f"the program ran out of its own time: it is given "
                       f"{budget.seconds:.0f} seconds for a message this long"
                       if budget is not None else "the program ran out of its own time")
            elif kind == "timeout" and count == 1:
                why = _reason(exc, bearer) + ". " + _COLD_START
            else:
                why = _reason(exc, bearer)
            break
        done.append(index)
    if not why:
        return _merge(rows, k), ""
    if count == 1:
        return [], why
    left_out = [i for i in range(count) if i not in done]
    total = len(prompt.encode("utf-8"))
    searched = ", ".join(_part(pieces[i], i + 1, count) for i in sorted(done)) or "none"
    missed = ", ".join(_part(pieces[i], i + 1, count) for i in left_out)
    return _merge(rows, k), (
        f"this message is {total:,} bytes, too long for one search, so it was split into "
        f"{count} parts. Searched: {searched}. NOT searched: {missed}. Why: {why}")


def format_memory(prompt: str, *, budget: "Budget | None" = None) -> str:
    """The memories most like the message and the people it names, with a
    notice first for whichever of the two could not be fetched."""
    if not prompt or not prompt.strip():
        return ""
    budget = budget or Budget(_seconds_for(prompt))
    lucent_url, bearer, auth, _ = _setup()
    if not bearer:
        return _no_key_notice(SEARCH, PEOPLE)
    failures: dict[str, str] = {}
    memory_bullets = persons_block = ""
    k = 3
    try:
        persons_block = _known_persons_block(lucent_url, auth, prompt, budget)
    except Exception as exc:  # noqa: BLE001
        failures[PEOPLE] = _reason(exc, bearer)
    try:
        memories, problem = _search_all(
            prompt, lambda piece: _retrieve(lucent_url, auth, query=piece, k=k, min_score=0.50,
                                            budget=budget),
            budget, k, bearer)
        memory_bullets = _bullets(memories[:k])
        if problem:
            failures[SEARCH] = problem
    except Exception as exc:  # noqa: BLE001 - named in the notice
        failures[SEARCH] = _reason(exc, bearer)
    blocks = []
    if failures:
        blocks.append(failure_notice(failures))
    if persons_block:
        blocks.append(persons_block)
    if memory_bullets:
        blocks.append(f"<relevant-memory>\n{memory_bullets}\n</relevant-memory>")
    return "\n\n".join(blocks)


def _standing_chunks(rows: list[dict]) -> list[str]:
    """The rules' bullets packed whole into chunks under the hook limit."""
    chunks: list[str] = []
    current = ""
    for bullet in (_bullets([row]) for row in rows):
        if not bullet:
            continue
        if current and len(current) + 1 + len(bullet) > STANDING_CHUNK_CHARS:
            chunks.append(current)
            current = bullet
        else:
            current = f"{current}\n{bullet}" if current else bullet
    if current:
        chunks.append(current)
    return chunks


#: What a marker holds once it could not be removed and was emptied instead.
CLEARED = "cleared"


def _rules_delivered_in_session(session_id: str) -> bool:
    """Whether any piece of the rules was delivered in this session, whichever
    piece is asking, so every piece words a failure the same way."""
    try:
        for n in os.listdir(_state_dir()):
            if not n.startswith(f"{session_id}."):
                continue
            try:
                with open(os.path.join(_state_dir(), n)) as fh:
                    if fh.read().strip() == CLEARED:  # emptied: not delivered
                        continue
            except OSError:
                continue
            return True
        return False
    except OSError:
        return False


#: A marker older than this belongs to a session long over. A removed marker
#: costs, at worst, the rules being sent once more, never a rule missing.
MARKER_MAX_AGE_SECONDS = 14 * 24 * 3600


def _clear_old_markers(now: float | None = None) -> str:
    """Remove markers not touched for ``MARKER_MAX_AGE_SECONDS``; the problem,
    in words, if one could not be removed, else an empty string."""
    import time as _time
    now = _time.time() if now is None else now
    failed = 0
    try:
        names = os.listdir(_state_dir())
    except OSError:
        return ""
    for name in names:
        path = os.path.join(_state_dir(), name)
        try:
            if re.fullmatch(r"[A-Za-z0-9_-]{1,128}\.\d+", name) and os.path.isfile(path) \
                    and now - os.path.getmtime(path) > MARKER_MAX_AGE_SECONDS:
                os.remove(path)
        except OSError:
            failed += 1
    return (f"{failed} old marker file(s) could not be removed" if failed else "")


#: What a session-start event's ``source`` says about the context the mind has.
#: After either of these the conversation the rules were said in is gone.
CONTEXT_LOST_SOURCES = ("compact", "clear")
#: A fork has a new session id and so no markers of its own: its first message
#: sends the rules, and there is nothing to clear.
CONTEXT_KEPT_SOURCES = ("startup", "resume", "fork")


def session_started(event: dict) -> str:
    """What to tell the mind when a session starts or restarts; '' for nothing.

    When the context was compacted or cleared, the rules said earlier in this
    session are no longer in it, so this session's markers are cleared and the
    next message sends the rules again. Where this cannot be told (no usable
    session id, or no recognised source) or the clearing fails, the mind is
    told in plain words; the rules are then still sent, as far as can be made
    certain, and the mind is told where that cannot.
    """
    source = event.get("source")
    session_id = str(event.get("session_id") or "")
    usable = bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id))
    if source in CONTEXT_KEPT_SOURCES:
        return ""
    if source not in CONTEXT_LOST_SOURCES:
        unknown = ("the session-start event named no source this program knows, "
                   "so it cannot tell whether the rules were lost")
        if not usable:
            return failure_notice({"the check on whether the rules are still in "
                                   "your context": unknown + "; this session has no "
                                   "usable id, so the rules are sent on every message"})
        return _forget_all(session_id, unknown)
    if not usable:
        return failure_notice({"the rules already sent": (
            "the context was cut down but this session has no usable id, so "
            "the rules are sent on every message")})
    return _forget_all(session_id, "")


def _forget_all(session_id: str, why: str) -> str:
    """Make the next message send the rules again, and say plainly if that
    could not be made certain. ``why`` is a reason to tell the mind even when
    the clearing works."""
    problems: list[str] = []
    try:
        names = [n for n in os.listdir(_state_dir()) if n.startswith(f"{session_id}.")]
    except FileNotFoundError:
        names = []
    except OSError as exc:
        names = []
        problems.append(f"the markers could not be listed ({type(exc).__name__})")
    for name in names:
        path = os.path.join(_state_dir(), name)
        try:
            os.remove(path)
        except OSError:
            try:  # cannot remove: make it match no rule set
                with open(path, "w") as fh:
                    fh.write(CLEARED)
            except OSError as exc:
                problems.append(f"the marker {name} could neither be removed nor "
                                f"emptied ({type(exc).__name__})")
    notes: dict[str, str] = {}
    if why:
        notes["the check on whether the rules are still in your context"] = (
            why + "; the rules are sent again on the next message")
    if problems:
        notes["the rules already sent"] = (
            "after the context was cut down the markers could not all be cleared: "
            + "; ".join(problems) + ". The rules may not be sent again, so treat "
            "your behaviour rules as possibly missing")
    return failure_notice(notes) if notes else ""


def format_standing(event: dict, slot: int, slots: int, *,
                    budget: "Budget | None" = None) -> str:
    """Piece ``slot`` of ``slots`` of the behaviour rules, once per session.

    The rules stay in the conversation once said, so they are sent on a
    session's first message and again only when the rule set itself changes,
    which keeps a rule added mid-session arriving on the next message. With no
    usable session id they are sent every message. A marker file per session
    and piece holds a fingerprint of the whole rule set. The last piece carries
    whatever the earlier ones did not, so a rule set grown past ``slots``
    pieces overflows there rather than vanishing.

    Nothing here is silent. A marker that cannot be read or written is named
    in the message's context, and the rules are still sent. A rules fetch that
    fails says so, and says whether rules were already delivered earlier in the
    session and so still stand but could not be re-checked.
    """
    import hashlib
    budget = budget or Budget(DEADLINE_SECONDS)
    lucent_url, bearer, auth, mind_id = _setup()
    if not bearer:
        # One notice per message: the first piece speaks for all of them.
        return _no_key_notice(RULES) if slot == 0 else ""
    session_id = str(event.get("session_id") or "")
    usable = bool(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id))
    state = os.path.join(_state_dir(), f"{session_id}.{slot}") if usable else ""
    notes: dict[str, str] = {}
    try:
        rows = _load_standing(lucent_url, auth, mind_id=mind_id, budget=budget)
    except Exception as exc:  # noqa: BLE001
        if slot != 0:
            return ""  # one notice per message, from the first piece
        why = _reason(exc, bearer)
        if usable and _rules_delivered_in_session(session_id):
            why += ("; the rules delivered earlier in this session still stand "
                    "but could not be re-checked on this message")
        return failure_notice({RULES: why})
    if not mind_id and slot == 0:
        notes[RULES] = ("this mind has no identity set, so only the rules shared "
                        "by every mind were looked for, not its own")
    chunks = _standing_chunks(rows)
    body = ""
    if slot < len(chunks):
        body = chunks[slot] if slot < slots - 1 else "\n".join(chunks[slot:])
    digest = hashlib.sha256("\n".join(chunks).encode("utf-8")).hexdigest()
    if body and state:
        try:
            with open(state) as fh:
                if fh.read().strip() == digest:
                    body = ""
        except FileNotFoundError:
            pass  # the first message of the session: nothing sent yet
        except OSError as exc:
            notes["the marker that records the rules were already sent"] = (
                f"it could not be read ({type(exc).__name__}), so the rules are "
                "sent again on this message")
        if body:
            try:
                os.makedirs(_state_dir(), exist_ok=True)
                cleanup = _clear_old_markers()
                if cleanup:
                    notes["the folder of old rule markers"] = cleanup
                with open(state, "w") as fh:
                    fh.write(digest)
            except OSError as exc:
                notes["the marker that records the rules were already sent (writing)"] = (
                    f"it could not be written ({type(exc).__name__}), so the "
                    "rules will be sent again on every message")
    blocks = []
    if notes:
        blocks.append(failure_notice(notes))
    if body:
        part = f" part {slot + 1} of {min(len(chunks), slots)}" if len(chunks) > 1 else ""
        blocks.append(f"<standing-rules{part}>\n{body}\n</standing-rules>")
    return "\n\n".join(blocks)


def format_injection(prompt: str, *, budget: "Budget | None" = None) -> str:
    """Every block in one payload on every message: the shape a mind whose
    settings still name the program once, with no pieces, asks for.

    An honest empty answer adds nothing and is not a failure. A fetch that
    cannot be made, is refused, is slow or sends something unreadable is named,
    each on its own, and the message still goes through.
    """
    if not prompt or not prompt.strip():
        return ""
    budget = budget or Budget(_seconds_for(prompt))
    lucent_url, bearer, auth, mind_id = _setup()
    if not bearer:
        return _no_key_notice(RULES, SEARCH, PEOPLE)
    notices: list[str] = []
    standing_bullets = ""
    try:
        standing_bullets = _bullets(
            _load_standing(lucent_url, auth, mind_id=mind_id, budget=budget))
        if not mind_id:
            notices.append(failure_notice({RULES: (
                "this mind has no identity set, so only the rules shared by "
                "every mind were looked for, not its own")}))
    except Exception as exc:  # noqa: BLE001
        notices.append(failure_notice({RULES: _reason(exc, bearer)}))
    memory = format_memory(prompt, budget=budget)
    blocks = []
    if standing_bullets:
        blocks.append(f"<standing-rules>\n{standing_bullets}\n</standing-rules>")
    if memory:
        blocks.append(memory)
    # Merge notices to a single first notice when there is more than one.
    return "\n\n".join(notices + blocks)


def _save_notes_notice(event: dict) -> str:
    """What a failed memory save after an earlier turn left for this message.
    Exactly one per-message entry calls this. A run the machinery started for
    itself, or one that is not a mind's own, neither shows nor clears notes.
    Whatever goes wrong here is itself named, never swallowed."""
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import save_notes
        if save_notes.self_started():
            return ""
        key = save_notes.conversation_key()
        if key is None:
            return ""
        return save_notes.collect(save_notes.notes_dir(), key,
                                  str(event.get("session_id") or ""))
    except Exception as exc:  # noqa: BLE001 - named in the message's context
        return failure_notice({"the check for memories that failed to save after "
                               "an earlier turn": f"it could not be made "
                               f"({type(exc).__name__}), so a failed save may have "
                               "gone unreported"})


def _unexpected_notice(exc: BaseException) -> str:
    text = f"{type(exc).__name__}: {' '.join(str(exc).split())}"
    secrets = [os.environ.get(name, "") for name in
               ("LUCENT_BEARER_TOKEN", "MIND_KEY", "COMMS_BEARER_TOKEN", "HIVE_TOOLS_TOKEN")]
    try:
        secrets.append(_key_file_state()[0])  # a key read from the file, as rotated
    except Exception:  # noqa: BLE001 - the notice must still be made
        pass
    for secret in secrets:
        if secret:
            text = text.replace(secret, "")
    text = text if len(text) <= _REASON_CAP else text[:_REASON_CAP].rstrip() + "…"
    return failure_notice({"the per-message program as a whole":
                           f"it stopped on an unexpected error ({text})"})


def _emit(injection: str, event_name: str = "UserPromptSubmit") -> None:
    if injection:
        sys.stdout.write(json.dumps({
            "hookSpecificOutput": {
                "hookEventName": event_name,
                "additionalContext": injection,
            }
        }))


def main() -> None:
    """Whatever goes wrong, the message goes through with the fault named in
    its context; the program never ends on an error nobody sees.

    ``--standing SLOT SLOTS`` sends one piece of the rules once per session;
    ``--session-start`` runs on a session-start event and, when the context was
    compacted or cleared, makes the rules go out again; ``--memory`` sends the
    memories and people; no argument sends everything.
    """
    event_name = "UserPromptSubmit"
    try:
        event = _read_event()
        args = sys.argv[1:]
        if args[:1] == ["--session-start"]:
            event_name = "SessionStart"
            injection = session_started(event)
        elif args[:1] == ["--standing"]:
            _extract_prompt(event)
            injection = format_standing(event, int(args[1]), int(args[2]))
        elif args[:1] == ["--memory"]:
            injection = format_memory(_extract_prompt(event))
            injection = "\n\n".join(x for x in (_key_file_notice(), _save_notes_notice(event),
                                                  injection) if x)
        else:
            injection = format_injection(_extract_prompt(event))
            injection = "\n\n".join(x for x in (_key_file_notice(), _save_notes_notice(event),
                                                  injection) if x)
    except BaseException as exc:  # noqa: BLE001 - reported, never swallowed
        if isinstance(exc, SystemExit):
            raise
        injection = _unexpected_notice(exc)
    _emit(injection, event_name)
    sys.exit(0)


if __name__ == "__main__":
    main()
