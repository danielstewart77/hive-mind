"""Every route this gateway serves, and who may reach it.

One table rather than a decorator per route, so a route added later cannot
ship open by somebody forgetting to guard it: `user_access.DEFAULT_RULE` is
`ADMIN`, and `test_comms_route_classification` refuses to go green while any
route is unclassified. Forgetting therefore costs an admin-only route, which
is noticed immediately by whoever needed it, rather than an open one, which is
noticed by nobody.

The classification preserves today's credential for every route it does not
mean to change. Routes that are admin-only now stay `ADMIN` — the mind
machinery which calls `carry-forward`, `pty-text` and `pty-activity` presents
the admin token, so widening them to the service token here would have been a
quiet loosening dressed up as a refactor. Routes the service token reaches now
and which belong to no person are `MACHINE`, and they keep reaching
everything, because a mind is not a person and has no conversations of its own
to be scoped to.

What changes is the person-driven set: a conversation's routes now resolve the
caller and refuse one who does not own the mind the conversation runs on.
"""

from __future__ import annotations

from comms.user_access import (
    ADMIN,
    MACHINE,
    CHANGE,
    OWNER,
    PUBLIC,
    SCOPED,
    Rule,
    RouteTable,
)

TABLE = RouteTable()

# --- No credential ---------------------------------------------------------
# `/sms/inbound` authenticates the sending device by HMAC over the body and is
# exempt from the bearer gate today; the signature is its credential and the
# bearer would be a second one no gateway sends. `/health` is not here: it took
# the bearer before this table existed, and opening it would be a loosening
# nobody asked for.
TABLE.add(Rule(PUBLIC), "POST /sms/inbound")

# --- A person's own conversation -------------------------------------------
# The session named in the path must run on a mind the caller owns. An admin,
# and the shared token on a hive naming no primary user, reach all of them.
TABLE.add(
    Rule(OWNER, param="session_id"),
    "GET /sessions/{session_id}",
    "DELETE /sessions/{session_id}",
    "POST /sessions/{session_id}/suspend",
    "POST /sessions/{session_id}/resume",
    "POST /sessions/{session_id}/reconcile-creation",
    "POST /sessions/{session_id}/message",
    # The gateway's wake (feature 2.1). The answer, the ask and the finish are
    # about a session of a mind the caller's owner owns; the handlers hold a
    # mind's own credential to the same owner. `watches` is addressed by the
    # asking conversation, which is the one it lists.
    "GET /sessions/{session_id}/answer",
    "POST /sessions/{session_id}/watch",
    "POST /sessions/{session_id}/watch/finish",
    "GET /sessions/{session_id}/watches",
    "GET /sessions/{session_id}/events",
    "GET /sessions/{session_id}/history",
    "POST /sessions/{session_id}/activate",
    "POST /sessions/{session_id}/model",
    "POST /sessions/{session_id}/interrupt",
    "POST /sessions/{session_id}/remote-control",
    "DELETE /sessions/{session_id}/remote-control",
    # Renaming is asked with the key of the person or mind asking; this says
    # which conversations are theirs.
    "PUT /sessions/{session_id}/name",
    # Both websockets. These are the reason the gate is pure ASGI — the HTTP
    # middleware comms used to rely on does not see them at all.
    "WS /sessions/{session_id}/stream",
    "WS /sessions/{session_id}/attach",
)

# --- A recognised caller, whose handler filters its own answer -------------
TABLE.add(
    Rule(SCOPED),
    "GET /sessions",
    "GET /sessions/names",
    # Creation names the mind it belongs to and the handler checks the caller
    # owns it. Nothing in the path identifies a conversation yet, so there is
    # nothing for an owner rule to resolve.
    "POST /sessions",
    # `/command` carries /kill, /switch, /prune and /status against
    # body-supplied references, and it lives outside the /sessions path
    # entirely — which is exactly why the table enumerates every route rather
    # than everything under one prefix.
    "POST /command",
)

# --- The machinery each mind runs -----------------------------------------
# Addressed by `(client_type, client_ref)` or by mind, not by a conversation
# the caller could own, so there is nothing here for an owner check to scope.
# A *mind's* own credential reaches these and a *person's* does not: every
# rotation hook, context report and turn-ledger write on the hive comes
# through here, and the one shared value they all used to present is gone.
TABLE.add(
    Rule(MACHINE),
    "POST /sessions/context",
    "POST /sessions/{session_id}/context",
    "GET /sessions/late-turns",
    "POST /sessions/arm-rotation",
    # The rotation summary. Addressed by the *conversation* id the hook
    # holds — a `conversation_id`, which is not a `sessions.id` and which no
    # lookup here can resolve — so the `OWNER` class refused every mind on
    # the hive the moment it was applied, and the carry-forward each
    # rotation composes was silently dropped. What the write has to be held
    # to is the mind named in its body, which `write_rotation_memory`
    # checks against the caller's own holder.
    "POST /sessions/{session_id}/rotation-memory",
    # A mind registering itself, which is why every mind used to need the
    # admin token. `broker_register_mind` refuses a holder that is not the
    # mind being written, so this class admits the machinery and the handler
    # decides which row it may touch.
    "POST /sessions/fire-rotation",
    "POST /sessions/record-turn",
    "POST /sessions/{session_id}/harness-state",
    # The three calls a mind makes about a conversation of its own: the
    # seed it is owed when it opens a terminal, and the prose and the
    # activity it tails out of that terminal's transcript. They were
    # admin-only, which is why every mind on the hive had to hold a value
    # that opens every other mind — the one thing this story exists to
    # end. `_require_own_session_mind` is stricter than this class on its
    # own: a `service` holder is refused, because a carry-forward is a
    # fully composed prompt and every surface bot holds a service value.
    "POST /sessions/{session_id}/pty-activity",
    "POST /sessions/{session_id}/pty-text",
    "GET /sessions/{session_id}/carry-forward",
    "GET /models",
    # The chief of staff's own recreate and report delivery read its own
    # mind's live conversations and wake state with its own key. The handlers
    # hold a mind to itself and refuse a service value; the admin credential
    # reads every mind's.
    "GET /minds/{mind_id}/wake-state",
    # A mind's own bot collecting the approval notices to say to the person
    # who owns that mind, and reporting whether each went. A mind's own key
    # reaches only its own; the handlers hold it to that.
    "GET /minds/{mind_id}/announcements",
    "POST /minds/{mind_id}/announcements/{request_id}/result",
    # What a mind's roles let it use (feature 10.18), read by its own role
    # guard on every tool call and hook event. A mind's credential reaches
    # only its own: `mind_grants` holds it to the mind in the path.
    "GET /minds/{mind_id}/grants",
    # Which minds hold a role, asked by a mind that has to know who it may
    # hand work to. Read now, only id and name, and only the asker's own
    # owner's minds: `role_holders` does that scoping, because the class
    # admits every mind on the hive and the answer must not cross owners.
    "GET /roles/{slug}/holders",
    # A bot asking who it answers, offering a message for judgement, and
    # carrying its install's existing allow-list entry across on first boot.
    # The service token, because every surface bot holds one and none of
    # these names a conversation: the read returns no phrase and no digest,
    # and the attempt is decided here against this clock rather than the
    # bot's.
    "POST /broker/minds/{mind_id}/surface-claim/attempt",
    "POST /broker/minds/{mind_id}/surface-claim/adopt",
    "GET /broker/messages",
    "GET /broker/conversations/{conversation_id}",
    "GET /secrets/{key}",
    "GET /secrets/scopes/{mind_name}",
    "GET /sms/inbound/enabled",
    "PUT /sms/inbound/enabled",
    # A harness reporting its own sub-agents. Addressed by the mind and the
    # harness's own agent id rather than by a conversation, so there is
    # nothing here for an owner check to scope; the handler holds the write
    # to the caller's own mind the way the rotation write does.
    "POST /staff/agents/events",
)

# --- Machinery routes a signed-in person's key also takes ------------------
# Feature 834, story 905: what the hive site asks for because a person asked
# is asked with that person's own key. A person's key reaches these as that
# person: the handlers hold a person who is not an administrator to the minds
# they own, and an administrator reaches all.
TABLE.add(
    Rule(MACHINE, person=True),
    "GET /health",
    "GET /sessions/live",
    "GET /broker/minds",
    "POST /broker/minds",
    "GET /broker/minds/{mind_id}/surface-claim",
    "POST /broker/messages",
)

# --- Admin only ------------------------------------------------------------
# Each of these takes only the admin token today and continues to.
TABLE.add(
    Rule(ADMIN),
    # Minting and revoking a user's credential. Admin, obviously: the route
    # that issues credentials cannot answer to one it issued.
)

# A signed-in person's key stands for that person: an administrator reaches
# these as the admin credential did; the owner of a mind reaches the ones that
# name a mind (`mind_param`), and nobody else.
TABLE.add(
    Rule(ADMIN, person=True),
    "GET /sessions/live/text",
    "GET /sessions/turns",
    "PUT /broker/minds/{mind_id}/owner",
    "DELETE /broker/minds/{name}",
    "PUT /credentials/{holder}",
    "DELETE /credentials/{holder}",
    "GET /credentials",
    "GET /diagnostics/errors",
    'POST /broker/minds/{mind_id}/rename/prepare',
    'POST /broker/minds/{mind_id}/rename/release',
    'GET /broker/minds/rename/capabilities',
)
TABLE.add(
    Rule(ADMIN, person=True, mind_param="mind_id"),
    "POST /broker/minds/{mind_id}/surface-claim/phrase",
    "POST /broker/minds/{mind_id}/surface-claim/bot",
    "DELETE /broker/minds/{mind_id}/surface-claim",
)
TABLE.add(Rule(ADMIN, person=True, mind_param="name"), "PUT /broker/minds/{name}")

# --- A secret scope for a mind: an administrator's own key, and no other ---
# The mind is named in the body, so the gate cannot read it; the handler holds
# the caller to an administrator. The keyring holds the hive's secrets, so the
# grant is an administrator's move (review 887, J4); a mind's key, a service
# and a person who is not an administrator are all refused.
TABLE.add(Rule(CHANGE), "POST /secrets/scopes", "DELETE /secrets/scopes")

# --- A change to one mind, asked with a person's key or a mind's key -------
# Neither the admin credential nor any service holder reaches these; the
# handler decides whether this caller may change the mind named in the path.
TABLE.add(
    Rule(CHANGE),
    *(f"{method} /broker/minds/{{mind_id}}/forward/{{tail:path}}"
      for method in ("GET", "PUT", "PATCH", "POST", "DELETE")),
)
