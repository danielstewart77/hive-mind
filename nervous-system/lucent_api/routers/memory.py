"""Memory (vector store) endpoints for the lucent-api nervous-system service.

Which mind a request speaks for is read off the credential it presented, never
off the request. `mind_id` used to arrive in the body — provenance on a write,
an opt-in filter on a read — behind one shared token every mind and every hook
on every host already held, so any holder could file a memory under any mind's
name and read every mind's memories. See `lucent_api.holder_access`.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from hive_logging import log_event

import hive_data

from lucent_api.holder_access import (
    MIND,
    SERVICE,
    SHARED,
    Caller,
    require_holder,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/memory", tags=["memory"])


def _decode(payload: str) -> Any:
    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        return {"error": "invalid_json_from_underlying_function", "raw": payload}


#: What each kind of refusal from the store is worth as a status code.
#:
#: Every one of these used to arrive as `{"error": str(e)}` at two hundred,
#: from a `except Exception` around the whole body. Against a local file that
#: was survivable, because the only way to get one was a bug. Against a
#: database over a socket, `Unreachable`, `TimedOut`, `NoConnectionAvailable`,
#: `TransactionAborted` and `Conflict` are all routine — and the callers are
#: detached `bash + jq + curl` hooks that check nothing, so a two-hundred
#: with an error in the body is a memory that was never written reported as a
#: turn that was remembered.
#:
#: Five-oh-three rather than five hundred for the ones a retry fixes: a
#: five-oh-three says the store is not answering *right now*, which is the
#: difference between "try the write again" and "this write will never work".
_REFUSALS: tuple[tuple[type[BaseException], int], ...] = (
    (hive_data.ValueRefused, 400),
    (hive_data.UnsettableColumn, 400),
    (hive_data.IdentityNotWritable, 400),
    (hive_data.Conflict, 409),
    (hive_data.MissingReference, 409),
    (hive_data.WriteRejected, 400),
    (hive_data.TimedOut, 504),
    (hive_data.NoConnectionAvailable, 503),
    (hive_data.Unreachable, 503),
    (hive_data.CredentialRefused, 503),
    (hive_data.DatabaseMissing, 503),
    (hive_data.NotInitialised, 503),
    (hive_data.NotConfigured, 503),
    (hive_data.TransactionAborted, 503),
    (hive_data.SchemaMismatch, 500),
)


#: Refusals about the store's own machinery. Their text names the database's
#: host, port, role or schema, which no caller of this route is owed: a mind
#: holding any key would read it. The full text goes to this service's log.
#: The floors are in it too (review 887, m5): a bare `WriteRejected` carries
#: raw Postgres text — a role, a table — and any kind added to `hive_data`
#: later arrives as its base until it is named.
_INFRASTRUCTURE = (
    hive_data.Unreachable, hive_data.CredentialRefused, hive_data.DatabaseMissing,
    hive_data.NotConfigured, hive_data.SchemaMismatch,
    hive_data.WriteRejected, hive_data.HiveDataError,
)


def _infrastructure_refusal(exc: hive_data.HiveDataError, code: int) -> HTTPException:
    """The refusal a caller is shown for a fault in the store itself: a plain
    sentence naming the kind, with the detail kept in the log."""
    log.error("memory store fault (%s): %s", type(exc).__name__, exc)
    return HTTPException(
        code,
        f"The memory store could not do that ({type(exc).__name__}). "
        "The detail is in the memory store's log.")


async def _answered(work: Any) -> Any:
    """Await one memory operation, or refuse with the reason it refused.

    The exception's own message is the body, because `hive_data` writes
    refusals as sentences that name the rule and the remedy — and a hook
    logging a status line plus that sentence is the only record anybody
    reads when a nightly write stops landing. The store's own machinery is
    the exception to that, judged on the matched entry's own kind: the narrow
    constraint kinds keep their sentences, and a refusal whose text is the
    database's — a role, a table, a host — goes to the log (review 887, m5).
    """
    try:
        return await work
    except hive_data.HiveDataError as exc:
        for kind, code in _REFUSALS:
            if isinstance(exc, kind):
                if kind in _INFRASTRUCTURE:
                    raise _infrastructure_refusal(exc, code) from exc
                raise HTTPException(code, str(exc)) from exc
        raise _infrastructure_refusal(exc, 500) from exc


# ---- Request schemas ----


class StoreBody(BaseModel):
    content: str
    data_class: str
    #: Only a service acting on a mind's behalf, or an admin, may name this —
    #: and a mind may name the literal `shared` to write a hive-wide rule.
    #: Anything else is refused rather than quietly rescoped. It defaulted to
    #: "ada" for most of this store's life, which is how an unattributed
    #: write ended up with somebody's name on it.
    mind_id: str | None = None
    tier: str = "contextual"
    tags: str = ""
    source: str = "user"
    as_of: str | None = None
    expires_at: str | None = None
    recurring: bool | None = None
    codebase_ref: str | None = None


# The old query string was capped by uvicorn's request-line limit: a prompt
# past ~68 KB was refused at the HTTP layer, instantly, before the embedder
# was touched. A body has no such ceiling, and `_embed` is a synchronous call
# to Ollama, which serialises. A 200 KB prompt holds the embedder for ~22
# seconds, and every caller's timeout is 2 or 3 — so one oversized paste
# starves contextual retrieval for every mind on the hive, silently, because
# each hook swallows its timeout and injects nothing.
#
# So the ceiling is kept and made explicit. Well above any real prompt
# (the largest carry-forward this hive composes is capped at 120 KB and does
# not come through here), and a refusal rather than a slow success.
MAX_QUERY_BYTES = 64 * 1024


class RetrieveBody(BaseModel):
    """Body for ``POST /memory/retrieve``.

    The query is a prompt — a mind's whole turn, sometimes its soul and
    recent memory with it. It travels in the body because a URL carrying
    that lands verbatim in Zeek's http.log, in uvicorn's access log and in
    Loki, where the sentinel then reads a mind's own context back as
    network events.
    """

    query: str = Field(min_length=1)
    mind_id: str | None = None
    k: int = Field(10, ge=1, le=50)
    tag_filter: str | None = None
    data_class: str | None = None
    min_score: float | None = Field(None, ge=0.0, le=1.0)
    mode: str = "vector"
    debug: bool = True


class UpdateBody(BaseModel):
    content: str = ""
    data_class: str = ""
    tags: str = ""
    mind_id: str = ""


# ---- Read endpoints ----


@router.get("/list")
async def memory_list(
    caller: Caller = Depends(require_holder),
    mind_id: str | None = Query(None),
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    tier: str | None = Query(None),
    data_class: str | None = Query(None),
) -> Any:
    """List memories sequentially by creation time.

    Optional ``tier``, ``mind_id``, and ``data_class`` filters. ``mind_id``
    is opt-in — omit for cross-mind reads (default REQ-006 behavior),
    pass exactly when you want a provenance filter (e.g. the
    bootstrap-loader's per-mind + ``shared`` standing-rules union).
    ``data_class`` is required for scoped cleanup sweeps; it was silently
    ignored prior to 2026-05-25, which caused a full-table wipe via a
    delete loop that trusted it as a filter.
    """
    from lucent_api.lucent_memory import memory_list as _memory_list

    return _decode(
        await _answered(
            _memory_list(
                offset=offset,
                limit=limit,
                mind_ids=caller.minds_for_read(mind_id),
                tier=tier,
                data_class=data_class,
            )
        )
    )


@router.get("/recent-decayed")
async def memory_recent_decayed(
    caller: Caller = Depends(require_holder),
    mind_id: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
) -> Any:
    """Top-N contextual entries scored by recency decay (REQ-024).

    Optional ``mind_id`` filter — opt-in per-mind read, same shape as
    ``/memory/list`` and ``/memory/retrieve``.
    """
    from lucent_api.lucent_memory import query_decayed

    return _decode(
        await _answered(
            query_decayed(limit=limit,
                          mind_ids=caller.minds_for_read(mind_id))
        )
    )


@router.post("/retrieve")
async def memory_retrieve(
    body: RetrieveBody, caller: Caller = Depends(require_holder)
) -> Any:
    """Semantic search — return top-k memories most relevant to the query.

    Optional filters:
      mind_id    — provenance filter, opt-in (omit for cross-mind).
      data_class — keep only entries matching the given class.
      min_score  — drop entries below this cosine similarity (0.0–1.0).
      mode       — ``vector`` (default, legacy cosine-only) or ``hybrid``
                   (cosine + recency multiplier + BM25 via FTS5, returned
                   in fixed buckets).
      debug      — when ``mode=hybrid``, include per-row debug block with
                   bucket label and component scores.
    """
    # Bytes, not characters: what the embedder and the wire both count, and a
    # prompt quoting a TUI transcript carries multi-byte box-drawing.
    size = len(body.query.encode("utf-8"))
    if size > MAX_QUERY_BYTES:
        raise HTTPException(
            413,
            f"query is {size} bytes; the limit is {MAX_QUERY_BYTES}. "
            "Refused here rather than held in the embedder, which is shared "
            "and serialises: a slow answer starves every other mind's turn.",
        )

    from lucent_api.lucent_memory import TextTooLongToSearch
    try:
        return await _retrieve_answer(body, caller)
    except TextTooLongToSearch as exc:
        # 422 with this marker: not a refusal of the caller, a text too dense to
        # search whole. The caller splits it smaller and asks again.
        raise HTTPException(422, f"FULL_READ: {exc}") from exc


async def _retrieve_answer(body: RetrieveBody, caller: Caller) -> Any:
    if body.mode == "hybrid":
        from lucent_api.lucent_memory import memory_retrieve_hybrid as _hybrid
        return _decode(
            await _answered(
                _hybrid(
                    query=body.query,
                    k=body.k,
                    mind_ids=caller.minds_for_read(body.mind_id),
                    min_score=body.min_score,
                    debug=body.debug,
                )
            )
        )

    from lucent_api.lucent_memory import memory_retrieve as _memory_retrieve

    return _decode(
        await _answered(
            _memory_retrieve(
                query=body.query,
                k=body.k,
                mind_ids=caller.minds_for_read(body.mind_id),
                tag_filter=body.tag_filter,
                data_class=body.data_class,
                min_score=body.min_score,
            )
        )
    )


async def _refuse_unless_owned(
    caller: Caller, memory_id: str, named: object = None
) -> None:
    """Refuse a row this caller may not change.

    `/list` and `/retrieve` are filtered by provenance, but these two routes
    name a row directly, so without this a mind could edit or delete any
    memory on the hive by id — and ids are sequential integers.

    Three things this is careful about:

    An admin changes anything. A **service** has to name the mind it is acting
    for; left unnamed it would otherwise reach every row on the hive by id,
    which is the widest hole in the file.

    A **mind** reaches its own rows and not the `shared` ones. It *reads*
    `shared` — those are the hive-wide standing rules, and reading them is the
    point — but one mind reassigning or deleting a rule that every other mind
    loads into its prompt is a mind quietly editing the hive's behaviour, and
    a kid's box should not be able to do it.

    Absent rows answer the same 404 as somebody else's, so the ids of other
    minds' memories cannot be found by walking the range.
    """
    if caller.is_admin:
        return
    if caller.role == SERVICE and not str(named or "").strip():
        raise HTTPException(
            400, "a service changing a memory must name the mind it acts for"
        )
    allowed = caller.minds_for_read(named)
    from hive_data import memory as store

    try:
        target = int(memory_id)
    except (TypeError, ValueError):
        # A path segment that is not a number matched no row under SQLite
        # either — `WHERE id = 'abc'` simply found nothing. Postgres refuses
        # the comparison outright, so without this the same request becomes
        # a five hundred instead of the four-oh-four it has always been.
        raise HTTPException(404, "Memory not found") from None
    row = await _answered(store.get(target))
    if row is None:
        raise HTTPException(404, "Memory not found")
    provenance = str(row["mind_id"] or "")
    if caller.role == MIND and provenance == SHARED:
        raise HTTPException(
            403,
            "a hive-wide rule is not one mind's to change; "
            "an administrator's own key removes it",
        )
    if allowed is not None and provenance not in allowed:
        raise HTTPException(404, "Memory not found")


# ---- Write endpoints ----


@router.post("/store")
async def memory_store(
    body: StoreBody, caller: Caller = Depends(require_holder)
) -> Any:
    """Store a memory with semantic embedding, filed under the mind whose
    credential was presented."""
    from lucent_api.lucent_memory import memory_store as _memory_store

    mind_id = caller.mind_for_write(body.mind_id)
    result = _decode(
        await _answered(
            _memory_store(
                content=body.content,
                data_class=body.data_class,
                tier=body.tier,
                tags=body.tags,
                source=body.source,
                mind_id=mind_id,
                as_of=body.as_of,
                expires_at=body.expires_at,
                recurring=body.recurring,
                codebase_ref=body.codebase_ref,
            )
        )
    )
    log_event(
        log, "memory.stored", memory_id=result.get("id") if isinstance(result, dict) else None,
        mind_id=mind_id, data_class=body.data_class, tier=body.tier,
        source=body.source, content_chars=len(body.content),
    )
    return result


@router.put("/{memory_id}")
async def memory_update(
    memory_id: str, body: UpdateBody, caller: Caller = Depends(require_holder)
) -> Any:
    """Update an existing memory's content, data_class, or tags.

    Reassigning a memory to a different mind is an admin's or a service's
    move. A mind rewriting a row's provenance to its own would be a way to
    take one, and rewriting it to somebody else's a way to plant one.
    """
    from lucent_api.lucent_memory import memory_update as _memory_update

    await _refuse_unless_owned(caller, memory_id, body.mind_id)
    mind_id = caller.mind_for_write(body.mind_id) if body.mind_id else ""
    result = _decode(
        await _answered(
            _memory_update(
                memory_id=memory_id,
                content=body.content,
                data_class=body.data_class,
                tags=body.tags,
                mind_id=mind_id,
            )
        )
    )
    log_event(log, "memory.updated", memory_id=memory_id, mind_id=mind_id or None,
              data_class=body.data_class or None, content_chars=len(body.content))
    return result


@router.delete("/{memory_id}")
async def memory_delete(
    memory_id: str, caller: Caller = Depends(require_holder)
) -> Any:
    """Delete a memory by ID, if it is the caller's to delete."""
    from lucent_api.lucent_memory import memory_delete as _memory_delete

    await _refuse_unless_owned(caller, memory_id)
    result = _decode(await _answered(_memory_delete(memory_id=memory_id)))
    log_event(log, "memory.deleted", memory_id=memory_id)
    return result
