# Session Prompt Composition

`hive-comms` owns the construction of every mind's session system prompt.
When a session is created, `comms` assembles its data blocks from
lucent (and from its own `session_memory` table), concatenates them into
a single string, and ships that string to the mind's backend in the
dispatch payload. The mind passes it through to its harness without
modification.

This document describes the contract: what `comms` builds, how it is
shipped, and what each block contains.

## Composition entry point

The composer lives at `comms/bootstrap_loader.py::compose_prompt_blocks`.
`comms/sessions.py::SessionManager.create_session` calls it once per new
session — first session, rotation, or otherwise — and passes the result
into the spawn payload.

The composer is best-effort: every fetch has a short timeout (5s). A read of the soul or
the recent memories that fails never blocks session spawn, but it is no longer
silent: a `<memory-read-failure>` block, first in the prompt, names what is
missing (the soul, "the newest memories loaded when this session opened", or
"the notes handed on from the previous session") and the real reason, says the
mind's own per-message memory search is a separate thing and unaffected, and
tells the mind to say so in its first reply. When every read works nothing is
added. The gateway reads no behaviour rules and does no per-message search.

## The blocks

The composed prompt is the concatenation of these blocks, in order,
separated by blank lines. Empty blocks are dropped.

| Block | Source | Cap | Wrapping tag |
|---|---|---|---|
| Soul | lucent KG — `Mind` node `soul_values`, scoped by the mind's UUID | no cap | `<soul>…</soul>` |
| Decay-weighted recent | lucent vector store — `GET /memory/recent-decayed?mind_id=<uuid>&limit=20` | 6000 chars (~1500 tokens) | `<recent-memory>…</recent-memory>` |
| Session-memory carry-forward | comms's `session_memory` SQLite table — latest row for `(mind_id, client_ref)` | n/a | `<session-memory>…</session-memory>` |

### Soul

The soul block is the mind's identity in its own voice. The composer
issues `POST /graph/query` with `{"names": ["<Mind.capitalize()>"], "depth": 1}`
against lucent, pulls `properties.soul_values` from the first matching
node, and wraps each entry as a line inside `<soul>…</soul>`.

`soul_values` is a list of first-person statements. They are the
authoritative identity content for the mind. The KG row is changed only
by the mind itself, through its own review of an identity proposal; the
Stop hook has not touched it since 2026-12-07.

### Behaviour rules are not composed here

The gateway does not fetch behaviour rules, and does not search memories against
the user's message. Both are done by the mind's own per-message program, with the
mind's own key. The gateway loads only what a session needs once, when it opens
or rotates: the soul, the mind's twenty newest memories (weighted by age, no
search, no user message) and the notes handed on from the previous session.

### Decay-weighted recent

A top-20 query against the vector store, scored by recency decay over
the mind's own writes. Each row is rendered as a single bulleted line
tagged with its `data_class` and decay score, then wrapped in
`<recent-memory>…</recent-memory>`. The block is truncated to the
6000-char cap on a paragraph boundary if longer.

### Session-memory carry-forward

When a session rotates (token threshold crossed), the Stop hook posts a
carry-forward envelope to `POST /sessions/{sid}/rotation-memory`. The
envelope is stored in comms's local `session_memory` table keyed by
`(mind_id, client_ref)`. On the next session for the same surface, the
composer reads the most recent row for the pair and wraps its
`carry_forward` field as `<session-memory>…</session-memory>`. Pre-B10
rows without the `carry_forward` field fall back to the raw body.

If the envelope carries a non-empty `continuation` list — user turns
accepted after rotation began whose assistant reply never completed
before `/clear` — the composer renders them in a distinct
`<pending-continuation>` block appended after `<session-memory>`. This
is the late-turn handoff: the watermarked merge from comms's durable
`session_turns` ledger (via `GET /sessions/late-turns`, queried by the
rotation Stop hook) ensures input sent during a rotation is answered by
the next session rather than lost. The continuation is single-source —
rendered only here, never duplicated into `carry_forward`.

A first session for a `(mind_id, client_ref)` pair produces no
session-memory block; the layer is empty until the first rotation
writes the first carry-forward row.

## Dispatch contract

`comms/sessions.py::_spawn` POSTs to the mind's backend
`<mind_url>/sessions` with the following payload shape:

```json
{
  "session_id": "<uuid>",
  "model": "<model>",
  "resume_sid": "<optional>",
  "surface_prompt": "<optional>",
  "allowed_directories": ["…"],
  "mind_name": "<short_name>",
  "client_ref": "<surface_ref>",
  "surface": "<raw surface address, e.g. telegram:<mind_uuid>>",
  "surface_id": "<surface_id>",
  "surface_label": "<display label, e.g. telegram>",
  "system_prompt_blocks": "<composed_string>"
}
```

The `system_prompt_blocks` field carries the entire composed string.
The mind backend reads it from the request body and passes it directly
to its harness:

- **Claude CLI** minds invoke `claude --append-system-prompt
  "$system_prompt_blocks" …`.
- **Codex CLI** minds prepend `system_prompt_blocks` to the surface
  prompt before invoking `codex exec`.

No mind composes any portion of the prompt. The mind is a thin spawner
that translates the dispatch payload into a harness invocation.

## Identity convention

Every lucent call inside the composer uses `mind_id=<UUID>` — the
canonical mind id read from the broker's `minds` table. Short names
(`ada`, `bob`, …) appear only in the `entity_name` field of the
graph-query call, where lucent looks up the `Mind` node by its
capitalized short-name string (e.g., `entity_name=Ada`).

The mind's own review writes back to the same KG node through the
store's soul route, which takes its own credential, so the next
composition picks up the new `soul_values`. The general graph routes
refuse `soul_values`.

## Withholding blocks from a mind

`HIVE_PROMPT_BLOCKS_OFF` withholds named blocks from named minds so a mind can be run without them and compared with
one that has them:

    HIVE_PROMPT_BLOCKS_OFF=bob=all,bilby=recent-memory+session-memory

Entries are comma-separated `mind=block+block`. The mind is its name or id,
or `*` for every mind. The blocks are `soul`, `recent-memory` and
`session-memory`; `all` is all three. Unset, or naming nothing that exists,
it withholds nothing. A pending continuation is never withheld: with
`session-memory` off the carry-forward is dropped and the unanswered turn
still arrives.

Set in the `hive-comms` environment it needs a restart to change. Left unset,
the same value is read from `/data/prompt_blocks_off` inside the container
(`nervous-system/data/prompt_blocks_off` on the host), entries separated by
commas or newlines, at every compose — so writing or deleting that file takes
effect at the mind's next spawn or rotation with no restart.

## When a read fails or finds nothing

The session still starts. A `<memory-read-failure>` block comes first in the
opening context. A read that failed is named with the real reason; something the
read found missing (no soul recorded for the mind) is told in its own words; the
mind's own record not being readable is named, and the soul is then not looked
for under a made-up name. When every read works, nothing is added.
